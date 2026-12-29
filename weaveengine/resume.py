"""Identity checks for in-session continuation of validated search checkpoints."""
from dataclasses import asdict
import hashlib
from pathlib import Path

RUNTIME_FIELDS = {
    'modo_completude', 'estagnacao_minutos', 'completude_minutos',
    'negociacao_adicional_min', 'workers', 'dados_frios_ssd', 'gpu_compute',
    'gpu_drawing', 'show_outlines', 'show_names', 'search_time_limit',
    'optimization_time_limit', 'connection_target', 'time_limit',
    'humanizacao', 'faixas37', 'humanizacao_respiro', 'humanizacao_curvas', 'humanizacao_barramentos', 'humanizacao_restricoes', 'humanizacao_pads',
    'humanizacao_vias', 'humanizacao_alimentacao',
    # Only ranks future search proposals. Saved geometry, gate IDs and rules are independent of it.
    'campo_congestionamento',
    'memoria_bloqueios',
    'repulsao_mostrar',
}


def compatible_settings(settings):
    return {key: value for key, value in asdict(settings).items() if key not in RUNTIME_FIELDS
            and not (key == "max_ripup_rounds" and settings.execution_mode == "phased")}


def stamp_resume(state, baseline, dsn, settings):
    out = dict(state)
    if getattr(dsn, 'uid', None):
        out["region_semantics"] = 1
        out['native_board'] = (dsn.uid, dsn.revision, dsn.redo)
    out['validated_result'] = baseline
    out['dsn_sha256'] = hashlib.sha256(Path(dsn).read_bytes()).hexdigest()
    out['resume_settings'] = compatible_settings(settings)
    out['rules_sidecar_sha256'] = sidecar_hash(dsn)
    return out


def verify_resume(dsn, settings, state):
    if state is None or 'validated_result' not in state:
        return
    if getattr(dsn,'uid',None) and state.get("region_semantics") != 1:
        raise ValueError("Regras das regiões EasyEDA atualizadas. Use Iniciar do zero.")
    if getattr(dsn, 'uid', None) and state.get('native_board') != (dsn.uid, dsn.revision, dsn.redo):
        raise ValueError('A placa ou o modo de preservar cobre mudou. Use Iniciar do zero.')
    if state.get('dsn_sha256') != hashlib.sha256(Path(dsn).read_bytes()).hexdigest():
        raise ValueError('O DSN mudou desde o checkpoint. Use Iniciar do zero.')
    saved = dict(state.get('resume_settings') or {})
    saved.setdefault('fanout_prioritario', False)
    for name in ('limitar_variantes_memoria', 'memory_limit_mb', 'memory_adaptive', 'memory_spill', 'portfolio'):
        saved.pop(name, None)
    for key in ("paralelo_negociacao", "localizar_em_lote"):
        if saved.pop(key, False):
            raise ValueError("Experimentos de negociação mudaram. Use Iniciar do zero.")
    previous_star = saved.pop('comp_star', False)
    saved.setdefault('ordem_ligacoes', 'comp_star' if previous_star is True else 'arrependimento')
    saved.setdefault('core_backend', 'python')
    saved.setdefault('easyeda_planos', 'obstaculos' if getattr(dsn, 'uid', None) else 'redes')
    # Checkpoints written before these controls used their default costs.
    from weaveengine.settings import Settings
    defaults = Settings()
    if not (getattr(dsn, 'uid', None) and saved.get('repulsao_modelo03') and saved.get('repulsao_peso')):
        saved.setdefault("repulsao_paralelismo", settings.repulsao_paralelismo)
    saved.setdefault('repulsao_modelo03', False if getattr(dsn, 'uid', None) and saved.get('repulsao_peso') else settings.repulsao_modelo03)
    for name in ('repulsao_peso', 'repulsao_base_pct', 'repulsao_alcance_mm'):
        saved.setdefault(name, getattr(defaults, name))
    for name in ('icm_marginal', 'historico_pct', 'decaimento_pct', 'amortecimento_rodadas', 'controle_vias_pct', 'pendencias_dirigidas',
                 "desvio_extra_mm", "fanout_plano_orfaos", "recuperacao_cascata", "agenda_precos_adaptativa",
                 "multiplicador_teto_precos",
                 "rodadas_estagnacao",
                 "saneamento_ponderado",
                 "legalizar_antes_checkpoint"):
        saved.setdefault(name, getattr(defaults, name))
    # Older native searches had no layer balancing. Legacy DSN routing is unaffected.
    saved.setdefault('fluxo_residual', False)
    saved.setdefault('coordenacao37', False)
    saved.setdefault('geometria_incremental', False if getattr(dsn, 'uid', None) else settings.geometria_incremental)
    saved.setdefault('balanceamento_camadas', False if getattr(dsn, 'uid', None) else settings.balanceamento_camadas)
    saved.setdefault('recuperacao_local', False)
    saved.setdefault('reconexao_dinamica33', False)
    for name in ('relaxamento_regional', 'proteger_planos', 'ganho_liquido', 'saidas_alternativas'):
        saved.setdefault(name, False)
    saved.pop('negociacao_adicional_min', None)
    if settings.execution_mode == "phased":
        saved.pop("max_ripup_rounds", None)
    for name in ('negociacao_mesmo_bloqueio', 'negociacao_bloqueios_diferentes'):
        saved.setdefault(name, getattr(defaults, name))
    for name in ('via_cost_factor', 'max_vias', 'layer_cost', 'fanout_reach', 'acabamento', 'respiro',
                 'respiro_folga_alvo_mm', 'estilo_cantos', 'remover_angulos_agudos', 'acabamento_alinhamento_graus',
                 'limite_local_mm', 'limite_medio_mm', 'busca_area_crescente',
                 'arrancar_seletivo', 'relaxamento_congestionado', 'relaxamento_maximo',
                 'relaxamento_saida_mm', 'relaxamento_rodadas', 'relaxamento_correntes'):
        saved.setdefault(name, getattr(defaults, name))
    saved.setdefault('easyeda_orfaos', not getattr(dsn, 'uid', None) or saved['easyeda_planos'] == 'obstaculos')
    if saved != compatible_settings(settings):
        raise ValueError('As regras/configurações de roteamento mudaram. Use Iniciar do zero.')
    if state.get('rules_sidecar_sha256') != sidecar_hash(dsn):
        raise ValueError('O arquivo de regras ao lado do DSN mudou. Use Iniciar do zero.')


def sidecar_hash(dsn):
    path = Path(dsn).with_suffix('.kicad_pro')
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
