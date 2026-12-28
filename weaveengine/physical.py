"""Bounded repair of exported EasyEDA copper using the independent SES check."""
from copy import copy
from math import dist


def _key(item):
    return item["kind"], item["id"], item.get("part")


def _culprits(issues, fixed=frozenset()):
    """Repair every reported conflict while preferring one local deletion."""
    groups = []
    for issue in issues:
        removable = [item for item in issue["items"] if item["kind"] in ("trace", "stub", "via")]
        if removable:
            groups.append(removable)
    selected = {}
    priority = {"stub": 0, "trace": 1, "via": 2}
    for items in sorted(groups, key=len):
        if any(_key(item) in selected for item in items):
            continue
        chosen = min(items, key=lambda item: ((item["kind"], item["id"]) in fixed, priority[item["kind"]], -item["id"]))
        selected[_key(chosen)] = chosen
    return list(selected.values())


def _remove(candidate, items, protected=frozenset()):
    wires = {item["id"] for item in items if item["kind"] in ("trace", "stub")}
    vias = {item["id"] for item in items if item["kind"] == "via"}
    stubs = set(candidate.stats.get("fanout_wires", ()))
    fixed_vias = {row["via"] for row in candidate.stats.get("priority_fanout", ()) if "via" in row}
    for via in candidate.vias:
        def reaches(wire):
            pts = candidate.polylines[wire]
            return (candidate.wire_net[wire] == via.net_id and pts and
                    min(dist(pts[0], via.centre), dist(pts[-1], via.centre)) <= 1e-6)

        if via.pad_id in vias:
            wires.update(w for w, ends in candidate.wire_pads.items() if via.pad_id in ends)
            wires.update(w for w in stubs if w in candidate.polylines and reaches(w))
        elif via.fanout and via.pad_id not in fixed_vias and any(
                w in candidate.polylines and reaches(w) for w in stubs & wires):
            if not any(w not in wires and reaches(w) for w in candidate.polylines):
                vias.add(via.pad_id)
    if any(("trace", w) in protected for w in wires) or any(("via", via) in protected for via in vias):
        return []
    # Keep the replay snapshot intact when modifying its draft geometry.
    for name in ("polylines", "wire_net", "wire_layer", "wire_pads", "teardrops"):
        setattr(candidate, name, dict(getattr(candidate, name)))
    removed = []
    for wire in sorted(wires):
        if wire not in candidate.polylines:
            continue
        removed.append(dict(kind="stub" if wire in stubs else "trace", id=wire,
                            net=candidate.board.net_names.get(candidate.wire_net[wire], str(candidate.wire_net[wire])),
                            layer=candidate.board.layers[candidate.wire_layer[wire]],
                            at=tuple(candidate.polylines[wire][0])))
        candidate.polylines.pop(wire)
        candidate.wire_pads.pop(wire, None)
        candidate.wire_net.pop(wire)
        candidate.wire_layer.pop(wire)
        candidate.teardrops.pop(wire, None)
    for via in candidate.vias:
        if via.pad_id in vias:
            removed.append(dict(kind="via", id=via.pad_id, net=candidate.board.net_names.get(via.net_id, str(via.net_id)),
                                layer="todas", at=via.centre))
    candidate.vias = [via for via in candidate.vias if via.pad_id not in vias]
    candidate.board = copy(candidate.board)
    candidate.board.pads = [p for p in candidate.board.pads if not p.is_via] + list(candidate.vias)
    candidate.stats.update(fanout=sum(p.fanout for p in candidate.vias), fanout_wires=sorted(stubs - wires))
    return removed


def repair(candidate, assess, can_continue, *, rounds=3):
    """Return a fresh audit of the changed candidate, within its search budget."""
    from weaveengine.execution import connection_counts, verified_connectivity

    candidate.stats["physical_stage"] = "candidate"
    measured, dfm = assess(candidate)
    journal = []
    valid = None
    fixed = {(kind, row[kind]) for row in candidate.stats.get("priority_fanout", ())
             for kind in ("stub", "via") if kind in row}
    regional = {(kind, ident) for kind, field in (("trace", "regional_wires"), ("via", "regional_vias"))
                for ident in candidate.stats.get(field, ())}
    fixed.update(regional)
    for _ in range(rounds):
        if measured.ok or not can_continue():
            break
        culprits = _culprits(measured.issues, fixed)
        if not culprits:
            break
        if any((item["kind"], item["id"]) in regional for item in culprits):
            break  # rejected checkpoints cannot discard already committed local copper
        if valid is None:
            valid, _ = connection_counts(verified_connectivity(candidate))
        if not can_continue():
            break
        removed = _remove(candidate, culprits, regional)
        if not removed:
            break
        if fanout := candidate.stats.get("priority_fanout"):
            removed_keys = {(item["kind"], item["id"]) for item in removed}
            for row in fanout:
                for kind in ("stub", "via"):
                    if kind in row and (kind, row[kind]) in removed_keys:
                        rules = sorted({issue["rule"] for issue in measured.issues if issue.get("rule")
                                        and any(item["kind"] == kind and item["id"] == row[kind]
                                                for item in issue["items"])})
                        row.update(reason="physical_rule", detail=",".join(rules) or "dependent_copper")
        after, _ = connection_counts(verified_connectivity(candidate))
        journal.append(dict(removed=removed, connections_lost=valid - after,
                            issues=measured.issues))
        valid = after
        candidate.stats["physical_stage"] = "repair"
        if not can_continue():
            # The caller cannot admit a late candidate. Keep the journal for diagnosis.
            break
        measured, dfm = assess(candidate)
    if journal:
        candidate.stats["physical_repairs"] = journal
    return measured, dfm
