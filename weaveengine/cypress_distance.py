"""Explicit pad-distance constraints; input distances never imply routing length.

SPDX-License-Identifier: Apache-2.0
"""
import json
import math
from pathlib import Path



def _text(value):
    return value.decode() if isinstance(value, bytes) else str(value)


def _number(value, name, positive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(name + " must be numeric")
    value = float(value)
    if not math.isfinite(value) or value < 0 or (positive and value == 0):
        raise ValueError(name + " must be finite and " + ("positive" if positive else "nonnegative"))
    return value


class DistanceConstraints:
    """Resolve explicit endpoints once, evaluate on the shared pin-position tensor.

    Classes are user-defined templates, not inferred electrical classifications.
    The native legalizer is unchanged: mandatory violations block publication.
    """

    def __init__(self, config, placedb, scale_factor):
        self.rules = []
        self.scale_factor = _number(float(scale_factor), "scale_factor", True)
        self.names = [_text(x) for x in placedb.node_names]
        self.nets = [_text(x) for x in placedb.net_names]
        self.owners = [int(x) for x in placedb.pin2node_map]
        self.pin_nets = [int(x) for x in placedb.pin2net_map]
        self.orientations = [_text(x) for x in placedb.node_orient]
        self.offsets = list(zip(
            [float(x) / self.scale_factor for x in placedb.pin_offset_x],
            [float(y) / self.scale_factor for y in placedb.pin_offset_y]))
        self.unit_factor = 1.0
        self.units = "bookshelf"
        self.tolerance = 0.0
        self._cache = {}
        if not isinstance(config, dict):
            raise ValueError("distance_constraints must be an object")
        unknown = set(config) - {"units", "bookshelf_units_per_mm", "tolerance", "classes", "rules"}
        if unknown:
            raise ValueError("Unknown distance configuration fields: " + str(sorted(unknown)))
        self.units = config.get("units", "bookshelf")
        if self.units == "mm":
            self.unit_factor = _number(config.get("bookshelf_units_per_mm"), "bookshelf_units_per_mm", True)
        elif self.units != "bookshelf":
            raise ValueError("units must be bookshelf or mm")
        elif "bookshelf_units_per_mm" in config:
            raise ValueError("bookshelf_units_per_mm requires units=mm")
        self.tolerance = _number(config.get("tolerance", 0), "tolerance")
        classes = config.get("classes", {})
        rules = config.get("rules", [])
        if not isinstance(classes, dict) or not isinstance(rules, list):
            raise ValueError("classes must be an object and rules a list")
        fields = {"min_distance", "max_distance", "weight", "required", "source"}
        for name, template in classes.items():
            if not isinstance(template, dict) or set(template) - fields:
                raise ValueError("Invalid class template: " + name)
        seen = set()
        for entry in rules:
            if not isinstance(entry, dict) or set(entry) - (fields | {"id", "class", "a", "b"}):
                raise ValueError("Invalid rule fields")
            name = entry.get("id")
            if not isinstance(name, str) or not name or name in seen:
                raise ValueError("Each rule needs a unique nonempty id")
            seen.add(name)
            class_name = entry.get("class")
            if class_name is not None and class_name not in classes:
                raise ValueError("Unknown class: " + str(class_name))
            rule = dict(classes.get(class_name, {}))
            rule.update(entry)
            a, b = self.resolve(rule.get("a")), self.resolve(rule.get("b"))
            if a == b:
                raise ValueError(name + ": endpoints must differ")
            lo = _number(rule.get("min_distance", 0), name + ".min_distance")
            hi = rule.get("max_distance")
            if hi is not None:
                hi = _number(hi, name + ".max_distance")
            if (hi is None and lo == 0) or (hi is not None and lo > hi):
                raise ValueError(name + ": invalid or empty distance interval")
            required = rule.get("required", False)
            if not isinstance(required, bool):
                raise ValueError(name + ": required must be boolean")
            self.rules.append(dict(id=name, class_name=class_name, a=a, b=b,
                                   min_distance=lo, max_distance=hi,
                                   weight=_number(rule.get("weight", 1), name + ".weight", True),
                                   required=required, source=rule.get("source", "user")))

    def resolve(self, endpoint):
        if not isinstance(endpoint, dict) or set(endpoint) - {"component", "net", "pin_id"}:
            raise ValueError("Endpoint must specify component and net, optionally pin_id")
        component, net = endpoint.get("component"), endpoint.get("net")
        matches = [i for i, owner in enumerate(self.owners)
                   if self.names[owner] == component and self.nets[self.pin_nets[i]] == net]
        if "pin_id" in endpoint:
            pin = endpoint["pin_id"]
            if isinstance(pin, bool) or not isinstance(pin, int) or pin not in matches:
                raise ValueError("pin_id does not match component/net")
            return pin
        if len(matches) != 1:
            raise ValueError("Endpoint %s/%s resolves to %d pads; supply a verified pin_id" %
                             (component, net, len(matches)))
        return matches[0]

    def inventory(self):
        return [dict(pin_id=i, component=self.names[n], net=self.nets[self.pin_nets[i]])
                for i, n in enumerate(self.owners)]

    def penalty(self, pin_pos):
        import torch
        if not self.rules:
            return pin_pos.sum() * 0
        key = (pin_pos.device, pin_pos.dtype)
        if key not in self._cache:
            kw = dict(device=pin_pos.device, dtype=pin_pos.dtype)
            self._cache[key] = (
                torch.tensor([r["a"] for r in self.rules], device=pin_pos.device, dtype=torch.long),
                torch.tensor([r["b"] for r in self.rules], device=pin_pos.device, dtype=torch.long),
                torch.tensor([r["min_distance"] for r in self.rules], **kw),
                torch.tensor([r["max_distance"] if r["max_distance"] is not None else float("inf") for r in self.rules], **kw),
                torch.tensor([r["weight"] for r in self.rules], **kw))
        a, b, lo, hi, weights = self._cache[key]
        xy = pin_pos.reshape(2, -1)
        # Cost is in configured units, independent of the internal site scaling.
        delta = (xy[:, a] - xy[:, b]) / (self.scale_factor * self.unit_factor)
        distance = torch.linalg.vector_norm(delta, dim=0)
        return (weights * (torch.relu(lo - distance).square() +
                           torch.relu(distance - hi).square())).sum()

    def audit(self, coordinates):
        """Coordinates are actual pad positions in original Bookshelf units."""
        results = []
        for rule in self.rules:
            a, b = coordinates[rule["a"]], coordinates[rule["b"]]
            d = math.hypot(a[0] - b[0], a[1] - b[1]) / self.unit_factor
            finite = math.isfinite(d)
            violation = max(0, rule["min_distance"] - d,
                            d - rule["max_distance"] if rule["max_distance"] is not None else 0) if finite else None
            satisfied = finite and violation <= self.tolerance
            results.append(dict(rule, distance=d if finite else None,
                                violation=violation, satisfied=satisfied))
        valid = all(r["distance"] is not None and (r["satisfied"] or not r["required"]) for r in results)
        return dict(valid=valid, units=self.units, tolerance=self.tolerance, rules=results)

    def audit_placement(self, filename):
        """Audit serialized positions, including rounding, after legalization.

        Orientation changes are intentionally unsupported in this first version.
        This same method can validate subsequent manual edits to a .pl file.
        """
        records = {}
        for line in Path(filename).read_text().splitlines():
            f = line.split()
            if len(f) >= 5 and f[3] == ":":
                if f[0] in records:
                    raise ValueError("Duplicate component in placement: " + f[0])
                records[f[0]] = (float(f[1]), float(f[2]), f[4])
        coordinates = {}
        for pin in {r[k] for r in self.rules for k in ("a", "b")}:
            node = self.owners[pin]
            name = self.names[node]
            if name not in records:
                raise ValueError("Missing constrained component: " + name)
            x, y, orientation = records[name]
            if orientation != self.orientations[node]:
                raise ValueError("Orientation changed for constrained component: " + name)
            dx, dy = self.offsets[pin]
            coordinates[pin] = (x + dx, y + dy)
        return self.audit(coordinates)


def build_constraints(params, placedb):
    config = getattr(params, "distance_constraints", {})
    if config == {}:
        return None
    constraints = DistanceConstraints(config, placedb, params.scale_factor)
    if not constraints.rules:
        return None
    # Reject modes whose pad geometry/export changes are not covered yet.
    for name in ("enable_rotation", "routability_opt_flag", "detailed_place_flag",
                 "detailed_place_engine", "macro_halo_x", "macro_halo_y"):
        if getattr(params, name, 0):
            raise ValueError("distance_constraints currently requires %s disabled/zero" % name)
    return constraints


def publish_checked(write, filename, constraints, placement_succeeded=True):
    """Write to a temporary candidate and publish only after distance audit."""
    target = Path(filename)
    candidate = target.with_name(target.name + ".candidate")
    report_path = target.with_name(target.name + ".distance.json")
    report = None
    try:
        if not placement_succeeded:
            raise ValueError("Placement did not complete; distance validation cannot certify it")
        write(str(candidate))
        report = constraints.audit_placement(candidate)
        report_path.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
        if not report["valid"]:
            raise ValueError("Mandatory distance constraints violated; see " + str(report_path))
        candidate.replace(target)
    except Exception as error:
        if report is None:
            report_path.write_text(json.dumps(dict(valid=False, error=str(error)), indent=2) + "\n")
        raise
    finally:
        if candidate.exists():
            candidate.unlink()
