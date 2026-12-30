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
        raise ValueError("Copper planes must be a list of regions.")
    normalized = []
    for index, row in enumerate(rows, 1):
        label = f"Copper plane {index}"
        if not isinstance(row, dict) or set(row) - {"layer", "net", "area", "bounds", "connection", "priority"}:
            raise ValueError(f"{label}: unknown fields or invalid region.")
        for name in ("layer", "net"):
            if not isinstance(row.get(name), str) or not row[name].strip():
                raise ValueError(f"{label}: enter exact, nonempty layer and net names.")
        if row.get("area") not in ("board", "rectangle"):
            raise ValueError(f"{label}: select the entire board or a rectangle.")
        if row.get("connection", "thermal") not in ("thermal", "solid"):
            raise ValueError(f"{label}: the connection must be a thermal relief or a solid connection.")
        priority = row.get("priority", 0)
        if type(priority) is not int or priority < 0 or priority > 2147483647:
            raise ValueError(f"{label}: priority must be an integer between 0 and 2147483647.")
        item = dict(layer=row["layer"], net=row["net"], area=row["area"],
                    connection=row.get("connection", "thermal"), priority=priority)
        if row["area"] == "rectangle":
            bounds = row.get("bounds")
            if not isinstance(bounds, (list, tuple)) or len(bounds) != 4 or any(
                    not _finite(value) for value in bounds):
                raise ValueError(f"{label}: enter four finite coordinates in mm.")
            if bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
                raise ValueError(f"{label}: the X and Y minima must be smaller than their respective maxima.")
            item["bounds"] = list(bounds)
        elif "bounds" in row:
            raise ValueError(f"{label}: a full-board plane does not use rectangle bounds.")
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
        raise ValueError("The board outline must enclose a valid area to create planes.")
    output = []
    for index, row in enumerate(rows, 1):
        label = f"Copper plane {index}"
        if layers.count(row["layer"]) != 1:
            raise ValueError(f"{label}: unknown or ambiguous layer: {row['layer']}.")
        if len(nets.get(row["net"], [])) != 1:
            raise ValueError(f"{label}: unknown or ambiguous net: {row['net']}.")
        layer, net = layers.index(row["layer"]), nets[row["net"]][0]
        policy = board.layer_constraints.get(layer)
        if policy and (net in policy.forbidden_nets or
                       (policy.allowed_nets and net not in policy.allowed_nets)):
            raise ValueError(f"{label}: the policy for layer {row['layer']} does not allow net {row['net']}.")
        shape = outline
        if row["area"] == "rectangle":
            x0, y0, x1, y1 = row["bounds"]
            shape = outline.intersection(box(x0, -y1, x1, -y0))
        pieces = [shape] if shape.geom_type == "Polygon" else list(getattr(shape, "geoms", ()))
        pieces = [piece for piece in pieces if piece.geom_type == "Polygon" and not piece.is_empty and piece.area > 0]
        if not pieces:
            raise ValueError(f"{label}: the region does not overlap the board.")
        for piece in pieces:
            output.append(dict(layer=row["layer"], net=row["net"],
                               outline=list(piece.exterior.coords)[:-1],
                               holes=[list(ring.coords)[:-1] for ring in piece.interiors],
                               priority=row["priority"], connection=row["connection"]))
    return output
