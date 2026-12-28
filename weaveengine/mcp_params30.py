"""Session-only search parameters. No project writes or routing state changes."""
from copy import deepcopy

from weaveengine.config_text import REPULSION_RANGES
from weaveengine.settings import (
    DESCRIPTIONS, FANOUT_REACH_RANGE, LAYER_COST_RANGE, VIA_COST_FACTOR_RANGE, Settings,
)


# Keep the MCP surface explicit even when the desktop gains new options.
_FLAGS = (
    "repulsao_modelo03", "campo_congestionamento", "fluxo_residual",
    "balanceamento_camadas", "recuperacao_local",
)
_RANGES = {
    "via_cost_factor": VIA_COST_FACTOR_RANGE,
    "fanout_reach": FANOUT_REACH_RANGE,
    **{name: REPULSION_RANGES[name][:2] for name in (
        "repulsao_peso", "repulsao_alcance_mm", "repulsao_paralelismo", "repulsao_base_pct",
    )},
}
_NAMES = (*_FLAGS, *_RANGES, "layer_cost")


def describe() -> dict:
    """The editable subset, independent of a board or a client's prior settings."""
    specs = {name: dict(type="boolean") for name in _FLAGS}
    for name, (lo, hi) in _RANGES.items():
        specs[name] = dict(type="integer" if name == "repulsao_base_pct" else "number",
                           minimum=lo, maximum=hi)
    lo, hi = LAYER_COST_RANGE
    specs["layer_cost"] = dict(type="object", minProperties=1,
                               additionalProperties=dict(type="number", minimum=lo, maximum=hi))
    for name, spec in specs.items():
        spec["description"] = DESCRIPTIONS[name][1]
    specs["layer_cost"]["description"] += (
        " Informe apenas os fatores a mudar, pelo nome exato de cada camada roteável."
        " Camadas bloqueadas ou exclusivas continuam reservadas.")
    specs["recuperacao_local"]["description"] += (
        " Inclui a recuperação harmônica quando há tempo e pendências elegíveis.")
    specs["fanout_reach"]["description"] += " Também afeta a isenção de campo na saída dos pads."
    return specs


def _layer_patch(settings, value, layers):
    if layers is None or type(value) is not dict or not value:
        raise ValueError("layer_cost exige uma placa e um objeto com fatores por nome de camada.")
    allowed = set(layers)
    reserved = {p["layer"] for p in settings.layer_policies if p["mode"] in ("exclusive", "blocked")}
    if any(type(name) is not str or name not in allowed or name in reserved for name in value):
        raise ValueError("Camada inexistente, sem roteamento ou reservada em layer_cost.")
    if Settings._field_error("layer_cost", value):
        raise ValueError("Use fatores numéricos de 1 a 10 em layer_cost.")
    return {name: float(factor) for name, factor in value.items()}


def adjust(settings: Settings, changes: dict, *, layers=None) -> tuple[Settings, dict]:
    """Derive a new experiment from the checkpoint. Empty changes restore its settings.

    The returned partial changes are replayable on the same base. Layer prices
    override individual names, never the route permissions on those layers.
    """
    if type(changes) is not dict or any(type(k) is not str or k not in _NAMES for k in changes):
        raise ValueError("Informe um objeto apenas com parâmetros de busca permitidos.")
    effective = deepcopy(settings)
    delta = {}
    for name, value in changes.items():
        if name == "layer_cost":
            patch = _layer_patch(settings, value, layers)
            changed = {key: cost for key, cost in patch.items()
                       if cost != settings.layer_cost.get(key, 1.)}
            if changed:
                effective.layer_cost.update(changed)
                delta[name] = changed
            continue
        if error := Settings._field_error(name, value):
            raise ValueError(f"{name} — {error}.")
        if name in _RANGES and name != "repulsao_base_pct":
            value = float(value)
        if getattr(settings, name) != value:
            setattr(effective, name, value)
            delta[name] = value
    effective.validate()
    warnings = []
    if "repulsao_base_pct" in changes and effective.repulsao_modelo03:
        warnings.append("A parcela base só atua no campo quadrático.")
    if "repulsao_paralelismo" in changes and not effective.repulsao_modelo03:
        warnings.append("O paralelismo do campo requer o modelo gaussiano.")
    if "repulsao_peso" in changes and not effective.repulsao_peso:
        warnings.append("A repulsão está desligada. A seleção coletiva pode manter o paralelismo.")
    if ("via_cost_factor" in changes or changes.get("balanceamento_camadas")) and (
            not effective.use_vias or not effective.max_vias or layers is not None and len(layers) < 2):
        warnings.append("O ajuste de troca de camada depende de vias permitidas e duas camadas roteáveis.")
    values = {name: deepcopy(getattr(effective, name)) for name in _NAMES}
    return effective, dict(changes=delta, values=values, warnings=warnings)
