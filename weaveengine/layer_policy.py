"""Explicit trace restrictions and preferences on physical copper layers.

Policies restrict traces, not pads or plated holes traversing a layer. Fixed
tracks remain fixed and are reported if a new policy conflicts with them.
"""
import json
import math
from dataclasses import dataclass, field


@dataclass(frozen=True)
class LayerConstraint:
    allowed_nets: frozenset[int] | None = None
    forbidden_nets: frozenset[int] = field(default_factory=frozenset)
    preferred_nets: frozenset[int] = field(default_factory=frozenset)
    preference_factor: float = .5

    def __post_init__(self):
        for name in ("allowed_nets", "forbidden_nets", "preferred_nets"):
            value = getattr(self, name)
            if name == "allowed_nets" and value is None:
                continue
            try:
                normalized = frozenset(value)
            except TypeError:
                raise ValueError(f"{name}: invalid net set") from None
            if any(type(net) is not int or net < 0 for net in normalized):
                raise ValueError(f"{name}: net IDs must be nonnegative integers")
            object.__setattr__(self, name, normalized)
        factor = self.preference_factor
        if type(factor) not in (int, float) or not math.isfinite(factor) or not 0 < factor <= 1:
            raise ValueError("The preference factor must be greater than zero and at most 1")

    def permits(self, net):
        return net not in self.forbidden_nets and (self.allowed_nets is None or net in self.allowed_nets)


MODES = frozenset({"free", "preferred", "exclusive", "blocked", "forbidden"})


def validate_policies(rows):
    """Validate schema without a board and return an independent canonical list."""
    if not isinstance(rows, list):
        raise ValueError("Layer policies must be a list")
    seen, normalized = set(), []
    for row in rows:
        if not isinstance(row, dict) or set(row) - {"layer", "mode", "nets", "preference_factor"}:
            raise ValueError("Invalid layer policy or unknown fields")
        layer, mode, nets = row.get("layer"), row.get("mode"), row.get("nets", [])
        if not isinstance(layer, str) or not layer.strip():
            raise ValueError("Enter the exact layer name")
        if layer in seen:
            raise ValueError(f"Duplicate policies for layer {layer}")
        seen.add(layer)
        if not isinstance(mode, str) or mode not in MODES:
            raise ValueError(f"Invalid mode for layer {layer}")
        if not isinstance(nets, list) or any(not isinstance(net, str) or not net.strip() for net in nets):
            raise ValueError(f"Invalid net list for layer {layer}")
        if len(nets) != len(set(nets)):
            raise ValueError(f"Duplicate nets on layer {layer}")
        if mode in {"preferred", "exclusive", "forbidden"} and not nets:
            raise ValueError(f"Select at least one net for layer {layer}")
        if mode in {"free", "blocked"} and nets:
            raise ValueError(f"Mode {mode} does not accept nets on layer {layer}")
        factor = row.get("preference_factor", .5)
        LayerConstraint(preference_factor=factor)
        normalized.append({"layer": layer, "mode": mode, "nets": list(nets), "preference_factor": float(factor)})
    return normalized


def apply_policies(board, rows):
    """Resolve exact CAD names transactionally; never silently drop a restriction."""
    rows = validate_policies(rows)
    layer_names = [*board.layers, *board.unrouted]
    if len(layer_names) != len(set(layer_names)):
        raise ValueError("Duplicate physical layer names prevent applying the policy")
    names = {}
    for net, name in board.net_names.items():
        if name in names and names[name] != net:
            raise ValueError(f"Ambiguous net name: {name}")
        names[name] = net
    constraints = {}
    for row in rows:
        if row["layer"] not in layer_names:
            raise ValueError(f"Unknown layer: {row['layer']}")
        unknown = set(row["nets"]) - names.keys()
        if unknown:
            raise ValueError("Unknown nets: " + ", ".join(sorted(unknown)))
        layer = layer_names.index(row["layer"])
        nets = frozenset(names[name] for name in row["nets"])
        mode = row["mode"]
        if mode == "preferred" and layer >= len(board.layers):
            raise ValueError(f"{row['layer']}: this layer does not allow traces. Choose a routable layer")
        if mode == "free":
            continue
        constraints[layer] = LayerConstraint(
            allowed_nets=nets if mode == "exclusive" else (frozenset() if mode == "blocked" else None),
            forbidden_nets=nets if mode == "forbidden" else frozenset(),
            preferred_nets=nets if mode == "preferred" else frozenset(),
            preference_factor=row["preference_factor"])
    for obstacle in board.obstacles:
        if obstacle.net_id < 0 or obstacle.via or obstacle.copper:
            continue
        for layer, constraint in constraints.items():
            if obstacle.on(layer) and not constraint.permits(obstacle.net_id):
                name = board.net_names.get(obstacle.net_id, str(obstacle.net_id))
                raise ValueError(f"The fixed trace on net {name} violates the policy for layer {layer_names[layer]}. "
                                 "Fix the trace in CAD or adjust the policy")
    board.layer_constraints = constraints


def policy_fingerprint(board):
    rows = [(layer, sorted(rule.allowed_nets) if rule.allowed_nets is not None else None,
             sorted(rule.forbidden_nets), sorted(rule.preferred_nets), rule.preference_factor)
            for layer, rule in sorted(board.layer_constraints.items())]
    return json.dumps(rows, separators=(",", ":"))


def policy_violations(result):
    """Check generated traces and pre-existing locked tracks; pads/vias are exempt."""
    board, violations = result.board, []
    for wire in result.polylines:
        layer, net = result.wire_layer.get(wire), result.wire_net.get(wire)
        if layer is None or net is None or not board.can_route(net, layer):
            violations.append({"wire": wire, "net": net, "layer": layer, "reason": "trace_layer_forbidden"})
    for index, obstacle in enumerate(board.obstacles):
        if obstacle.net_id < 0 or obstacle.via or obstacle.copper:
            continue
        for layer in range(len(board.layers) + len(board.unrouted)):
            constraint = board.layer_constraints.get(layer)
            if obstacle.on(layer) and constraint is not None and not constraint.permits(obstacle.net_id):
                violations.append({"obstacle": index, "net": obstacle.net_id, "layer": layer,
                                   "reason": "existing_fixed_copper"})
    return violations
