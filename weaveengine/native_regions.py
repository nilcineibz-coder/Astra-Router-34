"""User-defined native copper zones; never inferred electrical connections.

The GUI stores rectangle bounds in KiCad coordinates (mm, positive Y down in
the CAD file). Only the export adapter receives routing coordinates (Y negated).
"""
import math

from shapely.geometry import box


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def validate_regions(rows):
    """Validate the persisted schema without needing a loaded board."""
    if not isinstance(rows, list):
        raise ValueError("Planos de cobre devem ser uma lista de regiões.")
    normalized = []
    for index, row in enumerate(rows, 1):
        label = f"Plano de cobre {index}"
        if not isinstance(row, dict) or set(row) - {"layer", "net", "area", "bounds", "connection", "priority"}:
            raise ValueError(f"{label}: campos desconhecidos ou região inválida.")
        for name in ("layer", "net"):
            if not isinstance(row.get(name), str) or not row[name].strip():
                raise ValueError(f"{label}: camada e rede devem ter nomes exatos, não vazios.")
        if row.get("area") not in ("board", "rectangle"):
            raise ValueError(f"{label}: selecione placa inteira ou retângulo.")
        if row.get("connection", "thermal") not in ("thermal", "solid"):
            raise ValueError(f"{label}: conexão deve ser térmica ou sólida.")
        priority = row.get("priority", 0)
        if type(priority) is not int or priority < 0 or priority > 2147483647:
            raise ValueError(f"{label}: prioridade deve ser um inteiro entre 0 e 2147483647.")
        item = dict(layer=row["layer"], net=row["net"], area=row["area"],
                    connection=row.get("connection", "thermal"), priority=priority)
        if row["area"] == "rectangle":
            bounds = row.get("bounds")
            if not isinstance(bounds, (list, tuple)) or len(bounds) != 4 or any(
                    not _finite(value) for value in bounds):
                raise ValueError(f"{label}: informe quatro coordenadas finitas em mm.")
            if bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
                raise ValueError(f"{label}: mínimos X/Y devem ser menores que os máximos.")
            item["bounds"] = list(bounds)
        elif "bounds" in row:
            raise ValueError(f"{label}: placa inteira não usa limites de retângulo.")
        normalized.append(item)
    return normalized


def resolve_regions(board, rows):
    """Clip requested regions to the board, retaining cutouts and all islands.

An exclusive/forbidden trace policy also restricts the zone's net. Blocking new
tracks alone still permits an explicitly configured copper plane on that layer.
This function does not modify the board or give the routing graph new copper.
"""
    rows = validate_regions(rows)
    if not rows:
        return []
    layers = list(board.layers) + list(board.unrouted)
    nets = {}
    for net_id, name in board.net_names.items():
        if net_id >= 0:
            nets.setdefault(name, []).append(net_id)
    outline = board.outline
    if outline.is_empty or not outline.is_valid or outline.geom_type not in ("Polygon", "MultiPolygon"):
        raise ValueError("O contorno da placa deve ser uma área fechada e válida para criar planos.")
    output = []
    for index, row in enumerate(rows, 1):
        label = f"Plano de cobre {index}"
        if layers.count(row["layer"]) != 1:
            raise ValueError(f"{label}: camada desconhecida ou ambígua: {row['layer']}.")
        if len(nets.get(row["net"], [])) != 1:
            raise ValueError(f"{label}: rede desconhecida ou ambígua: {row['net']}.")
        layer, net = layers.index(row["layer"]), nets[row["net"]][0]
        policy = board.layer_constraints.get(layer)
        if policy and (net in policy.forbidden_nets or
                       (policy.allowed_nets and net not in policy.allowed_nets)):
            raise ValueError(f"{label}: a política da camada {row['layer']} não permite a rede {row['net']}.")
        shape = outline
        if row["area"] == "rectangle":
            x0, y0, x1, y1 = row["bounds"]
            shape = outline.intersection(box(x0, -y1, x1, -y0))
        pieces = [shape] if shape.geom_type == "Polygon" else list(getattr(shape, "geoms", ()))
        pieces = [piece for piece in pieces if piece.geom_type == "Polygon" and not piece.is_empty and piece.area > 0]
        if not pieces:
            raise ValueError(f"{label}: a região não cobre uma área da placa.")
        for piece in pieces:
            output.append(dict(layer=row["layer"], net=row["net"],
                               outline=list(piece.exterior.coords)[:-1],
                               holes=[list(ring.coords)[:-1] for ring in piece.interiors],
                               priority=row["priority"], connection=row["connection"]))
    return output
