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
    "recuperacao_local": ("Local recovery manager", "When progress stalls, check isolated pads on validated copper, try new vias and recover channels and signals. This uses search time.", "Negotiation"),
    "relaxamento_regional": ("Relax rules by region", "With relaxation enabled, identify pads without an escape early and advance after five rounds without local improvement.", "Negotiation"),
    "proteger_planos": ("Protect plane passages", "Increase the cost of crossing narrow sections of plane copper.", "Routing"),
    "ganho_liquido": ("Recover connections jointly", "Test several connections competing for the same passage. Validation must confirm a net gain in electrical connectivity.", "Negotiation"),
    "memoria_bloqueios": ("Remember blockages", "In EasyEDA, retry when a passage changes and revisit all open connections every ten rounds.", "Negotiation"),
    "saidas_alternativas": ("Alternative fanout escapes", "Try a short bent trace to reach a via or same-net copper on EasyEDA planes.", "Routing"),
    "negociacao_adicional_min": ("Additional negotiation (min)", "Shared time after the first local intervention. Zero uses all remaining search time.", "Negotiation"),
    "negociacao_mesmo_bloqueio": ("Rounds with the same blockage", "Wait this many rounds without local improvement before intervening when a blockage repeats.", "Negotiation"),
    "negociacao_bloqueios_diferentes": ("Rounds with different blockages", "Wait this many rounds without local improvement before intervening when blockages change.", "Negotiation"),
    "fanout_prioritario": ("Prioritize plane fanout", "Reserve power vias and stubs before routing signals in EasyEDA.", "Routing"),
    "core_backend": ("Planar map backend", "Select the backend that builds the routing map.", "Speed"),
    "execution_mode": ("Execution mode", "Search and optimization have separate limits. The search ends when it reaches the first enabled target.", "Execution"),
    "search_time_limit": ("Maximum search time (min)", "Planning, unlimited negotiation rounds and recovery share one deadline. Humanization starts from the best validated result. Zero uses only the connection target.", "Execution"),
    "connection_target": ("Valid connection target (%)", "Stop searching for new connections and vias when the target or time limit is reached. Zero disables the connection target.", "Execution"),
    "optimization_time_limit": ("Maximum optimization time (min)", "Shorten traces and move or remove existing vias while preserving valid connections. Zero disables optimization.", "Execution"),
    "modo_completude": ("When progress stalls", "Astra recovers one connection at a time. Choose whether to confirm before entering Completion mode.", "Execution"),
    "estagnacao_minutos": ("Time without new connections", "Each new validated connection restarts the timer. During negotiation, Astra also waits for six rounds of the same variant.", "Execution"),
    "completude_minutos": ("Maximum recovery time", "Recovery uses only the remaining search time. Humanization has a separate budget. Validation already in progress may finish after the deadline.", "Execution"),
    "acabamento": ("Finish", "Clean up EasyEDA trace geometry after the search.", "Routing"),
    "humanizacao": ("Humanize the final layout", "Adjust validated EasyEDA copper within the optimization time limit.", "Routing"),
    "respiro": ("Legacy spacing", "Retained for compatibility with earlier settings.", "Routing"),
    "humanizacao_respiro": ("Center traces after routing", "Move traces toward the middle of the available space after the search.", "Routing"),
    "respiro_folga_alvo_mm": ("Target spacing (× design clearance)", "Limit how far traces can move in open channels.", "Routing"),
    "humanizacao_curvas": ("Simplify bends", "Favor fewer bends and follow the selected corner style.", "Routing"),
    "humanizacao_restricoes": ("Constrained optimization", "During finishing, redistribute parallel sections together while preserving connections and routing channels.", "Routing"),
    "faixas37": ("Organize bundles in 45° lanes", "When finishing buses with 45° bends, simplify bends together while preserving trace order and verified connections.", "Routing"),
    "humanizacao_barramentos": ("Even out buses", "Align and evenly space adjacent traces that run together.", "Routing"),
    "humanizacao_pads": ("Align pad entries", "Try to approach each pad along its axis and through its center.", "Routing"),
    "humanizacao_vias": ("Align and clean up vias", "Align nearby vias and check whether unused vias can be removed.", "Routing"),
    "humanizacao_alimentacao": ("Widen power traces", "Use available space on plane nets or nets with a specified current.", "Routing"),
    "estilo_cantos": ("Corner style", "Choose how to draw corners in EasyEDA.", "Routing"),
    "remover_angulos_agudos": ("Remove acute angles", "Chamfer acute corners wherever clearance allows.", "Routing"),
    "acabamento_alinhamento_graus": ("Alignment tolerance (°)", "Merge segments whose directions differ by less than this angle.", "Routing"),
    "fanout_reach": ("Fanout reach (mm)", "Maximum distance from a pad to a via or plane on the same net in EasyEDA. Increase to 4 mm to try to reach more distant islands.", "Routing"),
    "easyeda_orfaos": ("Route orphan pads", "Try to connect isolated groups on each EasyEDA plane net with traces.", "Routing"),
    "easyeda_planos": ("EasyEDA planes", "Use as nets recalculates plane copper after routing. Preserve as obstacles reserves imported pours.", "Layers"),
    "layer_policies": ("Layer use", "Choose preferred, exclusive or prohibited nets for new traces on each layer. Names must match the imported design exactly.", "Layers"),
    "native_plane_validation": ("Validate plane connections during routing", "Requires KiCad and the native board linked to the DSN. In phased mode, validation of planes and configured regions uses phase time. When off, planes do not count toward search targets.", "Native"),
    "native_regions": ("Copper regions", "Explicit planes for native KiCad export. The exported copy requires a zone fill and DRC.", "Native"),
    "fabrication_profile": ("Fabrication rules", "JLCPCB is the recommended profile. Compare the values before replacing the general DSN rules.", "DFM"),
    "solder_mask_color": ("Solder mask color", "The color affects mask limits. It does not change copper clearances on its own.", "DFM"),
    "copper_weight": ("Maximum copper weight", "Choose the heaviest copper on any layer. This profile covers standard FR4 with 1 or 2 oz copper.", "DFM"),
    "edge_process": ("Board edge finish", "Minimum copper clearance is 0.20 mm for routed edges and 0.40 mm for V-cuts.", "DFM"),
    "require_good_dfm": ("Require Good or better", "Keep the Good targets and prevent local relaxation. Clear this option to allow relaxation.", "DFM"),
    "relaxamento_congestionado": ("Allow rule relaxation in congested areas", "Enable adaptive plane pad escapes in EasyEDA and local relaxation. Design and current limits still apply. Incompatible with Require Good or better.", "DFM"),
    "relaxamento_maximo": ("Maximum relaxation level", "Limit how far local rules can relax as the level increases.", "DFM"),
    "relaxamento_saida_mm": ("Pad escape length (mm)", "Maximum length of a narrowed section, measured from the pad edge.", "DFM"),
    "relaxamento_rodadas": ("Rounds without improvement", "Consecutive rounds without improvement before advancing one level.", "DFM"),
    "relaxamento_correntes": ("Current per net (A)", "Optional. Enter a JSON object such as {\"VCC\": 1.2}. Current sets a lower bound on the width of the narrowed section.", "DFM"),
    "routing_mode": ("Routing mode", "Select an initial set of parameters. You can still adjust individual settings.", "Speed"),
    "workers": ("Workers", "Start 1 to 6 variants in parallel. The engine may reduce this number based on available physical memory.", "Speed"),
    "dados_frios_ssd": ("Store cold data on SSD", "Store logs and checkpoints in a temporary folder on drive C: during the EasyEDA search.", "Speed"),
    "seed": ("Random seed", "Same seed and settings give the same result", "Speed"),
    "time_limit": ("Legacy refinement limit (min)", "Stop refinements in legacy mode. The initial search and validation may finish later.", "Execution"),
    "drc_rounds": ("Design-rule repair rounds", "Reroute attempts for traces that fail the final check", "Routing"),
    "use_vias": ("Use vias", "Let a connection change layer through vias where that is the cheaper way", "Routing"),
    "via_cost_factor": ("Via cost multiplier", "Values below 1 favor layer changes.", "Routing"),
    "max_vias": ("Maximum vias per connection", "Limit new vias per connection. Zero prevents new vias.", "Routing"),
    **{name: (*description, "Repulsion field") for name, description in REPULSION_TEXT.items()},
    "balanceamento_camadas": ("Balance layer usage", "In EasyEDA, compare routes on less busy layers to free contested channels. Net permissions and via limits still apply.", "Routing"),
    "layer_cost": ("Length cost per layer", "Values above 1 discourage use of that layer.", "Routing"),
    "global_selection": ("Global candidate selection", "Phase 1: choose routes for all nets together", "Routing"),
    "ordem_ligacoes": ("Connection order", "Comp-Star V2 groups EasyEDA connections into local, medium and long distances.", "Routing"),
    "limite_local_mm": ("Local connection limit (mm)", "Maximum straight-line length of a local connection in Comp-Star V2.", "Routing"),
    "desvio_extra_mm": ("Maximum extra detour length (mm)", "In EasyEDA, allow this much additional length beyond the reference route to avoid congestion. Zero compares costs without an automatic detour limit.", "Routing"),
    "limite_medio_mm": ("Medium connection limit (mm)", "Maximum straight-line length of a medium connection. Must exceed the local limit.", "Routing"),
    "regret_order": ("Commit in regret order", "Phase 2: most-constrained nets first", "Routing"),
    "lookahead": ("Look-ahead costs", "Airwire-crossing and barrier costs", "Routing"),
    "fanout_plano_orfaos": ("Plane fanout for orphan pads", "Look for a neck up to 2 mm long that reaches a via connected to an internal plane on the same net.", "Routing"),
    "recuperacao_cascata": ("Cascade recovery", "On congested boards, try up to four levels of displacement. Allow more copper to connect more terminals while keeping existing connections. Requires the updated Rust core.", "Routing"),
    "icm_marginal": ("Marginal ICM", "During initial selection, charge only for the extra congestion added by each trace.", "Routing"),
    "historico_pct": ("Proportional history (%)", "Use 0 to 10% of the current price. Zero keeps the classic schedule. Enabling history replaces the old adaptive schedule.", "Routing"),
    "decaimento_pct": ("History decay (%)", "Reduce proportional history by 0 to 20% per round.", "Routing"),
    "amortecimento_rodadas": ("Dampen consecutive setbacks", "Restore the best state after 1 to 6 rounds of severe deterioration. Zero disables this feature.", "Routing"),
    "controle_vias_pct": ("Via control (%)", "Set the gain for adjusting movable via costs each round, from 0 to 100%. Zero disables adjustment.", "Routing"),
    "pendencias_dirigidas": ("Recover connections by blockage", "After negotiation, try to free shared channels and find alternative via locations.", "Routing"),
    "agenda_precos_adaptativa": ("Adaptive pricing", "Raise the cost of gates that stay over capacity.", "Routing"),
    "multiplicador_teto_precos": ("Price cap multiplier", "Multiply the original price cap in the adaptive schedule.", "Routing"),
    "rodadas_estagnacao": ("Stagnation rounds", "Consecutive rounds without a reduction in congestion before doubling the history increment.", "Routing"),
    "saneamento_ponderado": ("Weighted cleanup", "Prioritize removals that resolve more conflicts per connection lost.", "Routing"),
    "legalizar_antes_checkpoint": ("Legalize before checkpoint", "Remove excess and fill gaps in the copy before drawing.", "Routing"),
    "coordenacao37": ("Plan escapes by component", "Group EasyEDA escapes and compare routes together from the start. Requires joint selection. Replaces the initial choice and keeps topological negotiation.", "Routing"),
    "geometria_incremental": ("Optimize geometry during search", "Compare bends and bundles before insertion and reorganize congested channels during EasyEDA negotiation.", "Routing"),
    "fluxo_residual": ("Predict gate demand", "In EasyEDA, favor detours to preserve passages with few alternatives. Clearances remain unchanged.", "Routing"),
    "reconexao_dinamica33": ("Dynamic net reconnection", "In EasyEDA, look for other terminals on the same net and recover connections removed by DRC. To reuse checkpoint copper, enable local recovery and phased search.", "Routing"),
    "campo_congestionamento": ("Avoid congested channels", "In EasyEDA, allow longer paths when they free channels needed by other connections.", "Routing"),
    "demand": ("Demand map", "Reserve scarce channels for nets that need them", "Routing"),
    "busca_area_crescente": ("Expanding search area", "Start near the endpoints and expand the search area when a route needs to leave the window.", "Routing"),
    "arrancar_seletivo": ("Selective rip-up during negotiation", "Remove only the connections needed to relieve overloaded gates.", "Routing"),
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
    "gpu_compute": ("Use GPU for geometry calculations", "Use CUDA to calculate batches of distances between traces. The CPU handles calculations when disabled or when no compatible GPU is available. Final validation stays on the CPU.", "Speed"),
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
            settings.load_warning = "Removed experiments ignored: " + ", ".join(obsolete)
            warnings.warn(settings.load_warning, UserWarning, stacklevel=2)
        if "fanout_prioritario" not in data:
            settings.fanout_prioritario = False
        removed = {"memory_adaptive", "memory_limit_mb", "memory_spill", "limitar_variantes_memoria"} & data.keys()
        if removed:
            settings.load_warning = "Legacy memory options ignored: " + ", ".join(sorted(removed))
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
            message = "Both options were enabled. Require Good or better took precedence over local relaxation."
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
            return None if type(value) is int and 1 <= value <= 1440 else "enter a whole number of minutes from 1 to 1440"
        if name == "negociacao_adicional_min":
            return None if type(value) is int and value >= 0 else "enter zero or a positive whole number of minutes"
        if name in ("negociacao_mesmo_bloqueio", "negociacao_bloqueios_diferentes"):
            return None if type(value) is int and value > 0 else "enter a positive integer"
        if name == "relaxamento_correntes":
            if not isinstance(value, dict):
                return "enter a JSON object with the current for each net in amperes"
            for net, amps in value.items():
                if not isinstance(net, str) or not net.strip() or type(amps) not in (int, float) \
                        or not math.isfinite(amps) or amps <= 0:
                    return "each net requires a name and a finite positive current"
            return None
        if name == "relaxamento_saida_mm":
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                return "enter a finite positive length"
            return None
        if name in ("limite_local_mm", "limite_medio_mm"):
            lo, hi = LIMITE_LOCAL_RANGE if name == "limite_local_mm" else LIMITE_MEDIO_RANGE
            if type(value) not in (int, float) or not lo <= value <= hi:
                return f"enter a length from {lo:g} to {hi:g} mm"
            return None
        if name == "respiro_folga_alvo_mm":
            if type(value) not in (int, float) or not 1 <= value <= 3:
                return "enter a multiplier from 1 to 3"
            return None
        if name == "acabamento_alinhamento_graus":
            if type(value) not in (int, float) or not 0 <= value <= 10:
                return "enter an angle from 0 to 10 degrees"
            return None
        if name == "fanout_reach":
            if type(value) not in (int, float) or not FANOUT_REACH_RANGE[0] <= value <= FANOUT_REACH_RANGE[1]:
                return "enter a reach from 0.5 to 6 mm"
            return None
        if name == "via_cost_factor":
            low, high = VIA_COST_FACTOR_RANGE
            if type(value) not in (int, float) or not low <= value <= high:
                return "enter a multiplier from 0.05 to 5"
            return None
        if name == "max_vias":
            low, high = MAX_VIAS_RANGE
            if type(value) is not int or not low <= value <= high:
                return "enter an integer from 0 to 12"
            return None
        if name == "layer_cost":
            if not isinstance(value, dict):
                return "enter an object with layer names and their multipliers"
            for layer, factor in value.items():
                if not isinstance(layer, str) or not layer.strip():
                    return "layer names cannot be empty"
                if type(factor) not in (int, float) or not LAYER_COST_RANGE[0] <= factor <= LAYER_COST_RANGE[1]:
                    return f"{layer}: enter a multiplier from 1 to 10"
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
            return None if isinstance(value, str) and value in dict(CHOICES[name]) else "unknown option"
        default = getattr(Settings(), name)
        if name in REPULSION_RANGES:
            low, high, _ = REPULSION_RANGES[name]
            if type(value) not in (int, float) or not low <= value <= high:
                return f"enter a number between {low} and {high}"
        if isinstance(default, bool):
            return None if type(value) is bool else "use true or false"
        if isinstance(default, int) and type(value) is not int:
            return "enter an integer"
        if isinstance(default, (int, float)):
            if type(value) not in (int, float) or not math.isfinite(value):
                return "enter a finite number"
            minimum = 1 if name in {"candidates", "reroute_candidates", "heuristic_weight", "workers",
                                    "relaxamento_rodadas", "multiplicador_teto_precos", "rodadas_estagnacao"} else 0
            if value < minimum:
                return f"minimum allowed: {minimum}"
            limit = {"historico_pct": 10, "decaimento_pct": 20, "amortecimento_rodadas": 6, "controle_vias_pct": 100}.get(name)
            if limit is not None and value > limit:
                return f"maximum allowed: {limit}"
            if name == "workers" and value > 6:
                return "maximum allowed: 6 workers"
            if name == "connection_target" and value > 100:
                return "maximum allowed: 100%"
        return None

    def validation_errors(self):
        errors = [f"{DESCRIPTIONS[f.name][0]}: {error}" for f in fields(self)
                  if (error := self._field_error(f.name, getattr(self, f.name)))]
        if (self._field_error("limite_local_mm", self.limite_local_mm) is None
                and self._field_error("limite_medio_mm", self.limite_medio_mm) is None
                and self.limite_medio_mm <= self.limite_local_mm):
            errors.append("The medium connection limit must exceed the local connection limit.")
        if (type(self.negociacao_mesmo_bloqueio) is int
                and type(self.negociacao_bloqueios_diferentes) is int
                and self.negociacao_bloqueios_diferentes < self.negociacao_mesmo_bloqueio):
            errors.append("The limit for different blockages must be at least as high as the limit for the same blockage.")
        if (type(self.via_diameter) in (int, float) and type(self.via_drill) in (int, float)
                and self.via_diameter > 0 and self.via_drill >= self.via_diameter):
            errors.append("The via diameter must be larger than the drill diameter.")
        if self.execution_mode == "phased" and self.search_time_limit == 0 and self.connection_target == 0:
            errors.append("Set at least one search target. Choose a time limit or a percentage of valid connections.")
        return errors

    def validate(self):
        errors = self.validation_errors()
        if errors:
            raise ValueError("\n".join(errors))

    def select_mode(self, mode):
        if mode not in PRESETS:
            raise ValueError("Unknown routing mode")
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
                    message = f"Cost ignored because routing layer {name} does not exist."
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
                notes.append("Congestion avoidance is unavailable in this installation. "
                             "The search will use the usual costs.")
        previous_via = (rules.via_diameter, rules.via_drill)
        diameter = self.via_diameter or rules.via_diameter
        drill = self.via_drill or rules.via_drill
        if drill >= diameter or drill <= 0:
            raise ValueError("The effective via diameter must exceed the drill diameter, which must be positive.")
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
                    raise ValueError(f"Could not verify electrical minimums for {project}: {error}") from error
                for name, field_name in {"min_track_width": "electrical_min_width", "min_clearance": "electrical_clearance",
                                         "edge_clearance": "electrical_edge", "min_drill": "electrical_via_drill",
                                         "via_diameter": "electrical_via_diameter", "via_annulus": "electrical_via_annulus",
                                         "hole_clearance": "electrical_hole_clearance"}.items():
                    value = minimums[name]
                    if not math.isfinite(value) or value < 0:
                        raise ValueError(f"Invalid electrical minimum in the KiCad project: {name}")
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
                notes.append(f"Plane nets with orphan pad recovery: {names}")
            else:
                notes.append(f"Plane nets excluded from trace routing ({len(board.plane_nets)}): {names}")
        if board.native_easyeda:
            rules.clearance = max(rules.clearance, rules.electrical_clearance)
        want_clearance = rules.clearance
        want_edge = rules.clearance if rules.edge_clearance is None else rules.edge_clearance
        rules.clearance = want_clearance + self.margin
        rules.edge_clearance = want_edge + self.margin
        rules.margin = self.margin
        if self.ordem_ligacoes == "comp_star_v2" and board.native_easyeda:
            notes.append(f"Comp-Star V2 active with limits of {self.limite_local_mm:g} and {self.limite_medio_mm:g} mm.")
        elif self.ordem_ligacoes == "comp_star":
            notes.append("Global Comp-Star ordering is active." if len(board.components) > 1 else
                         "Comp-Star is active. The board has at most one imported component. Angular ordering uses the geometric center of the pads.")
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
    "modo_completude": (("ask", "Ask first"), ("auto", "Automatically")),
    "relaxamento_maximo": (("25", "25%"), ("50", "50%"), ("75", "75%"), ("razoavel", "Fair")),
    "ordem_ligacoes": (("arrependimento", "Regret"), ("comp_star", "Comp-Star"),
                      ("comp_star_v2", "Comp-Star V2")),
    "estilo_cantos": (("arco", "Arc"), ("45", "45°"), ("nenhum", "None")),
    "easyeda_planos": (("redes", "Use as nets"), ("obstaculos", "Preserve as obstacles")),
    "core_backend": (("python", "Python"), ("rust", "Rust")),
    "execution_mode": (("phased", "Separate search and optimization"), ("legacy", "Legacy engine")),
    "routing_mode": (("speed", "Speed"), ("balanced", "Balanced"), ("quality", "Quality"), ("complete", "Maximum completion"), ("short", "Shortest copper")),
    "fabrication_profile": (("jlcpcb", "JLCPCB — recommended"), ("original", "Keep original rules")),
    "solder_mask_color": tuple(COLORS.items()),
    "copper_weight": (("1oz", "Up to 1 oz"), ("2oz", "Up to 2 oz")),
    "edge_process": (("routed", "Milling"), ("vcut", "V-cut")),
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
    project = (os.path.splitext(dsn_path)[0] + ".kicad_pro") if dsn_path else ""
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
        return {key: (getattr(rules, key), "from the EasyEDA Pro project") for key in RULES}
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
        stem = os.path.basename(os.path.splitext(dsn_path or "board.dsn")[0])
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
