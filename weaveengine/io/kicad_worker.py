"""Isolated KiCad Python worker. Run with KiCad's Python, never import in the GUI."""
import json
import math
from pathlib import Path
import re
import sys
import traceback

import wx

# The worker has no event loop or interactive owner. Debug builds otherwise
# open a modal wx assertion dialog instead of returning an API error.
wx.DisableAsserts()
wx.Log.SetActiveTarget(wx.LogStderr())
import pcbnew


def point(value):
    return [int(value.x), int(value.y)]


def pad_records(board):
    records = []
    for footprint in board.GetFootprints():
        for pad in footprint.Pads():
            layers = [int(layer) for layer in pad.GetLayerSet().Seq() if pcbnew.IsCopperLayer(layer)]
            if not layers or not pad.GetNumber():
                continue
            records.append(dict(ref=footprint.GetReference(), pin=pad.GetNumber(), net=pad.GetNetname(),
                                position=point(pad.GetPosition()), size=point(pad.GetSize()),
                                drill=point(pad.GetDrillSize()), shape=int(pad.GetShape()),
                                orientation=pad.GetOrientation().AsDegrees(), layers=layers))
    return sorted(records, key=lambda row: (row["ref"], row["pin"], row["position"]))


def footprint_records(board):
    return sorted([dict(ref(fp.GetReference(), fp)) for fp in board.GetFootprints()], key=lambda row: row["ref"])


def ref(name, footprint):
    return dict(ref=name, position=point(footprint.GetPosition()),
                orientation=footprint.GetOrientationDegrees(), layer=int(footprint.GetLayer()),
                library=footprint.GetFPIDAsString(), value=footprint.GetValue(), locked=footprint.IsLocked())


def track_record(track, include_identity=True):
    width = track.GetWidth(track.TopLayer()) if isinstance(track, pcbnew.PCB_VIA) else track.GetWidth()
    row = dict(kind=type(track).__name__, net=track.GetNetname(), start=point(track.GetStart()),
               end=point(track.GetEnd()), width=int(width), layer=int(track.GetLayer()))
    if isinstance(track, pcbnew.PCB_VIA):
        row.update(drill=int(track.GetDrillValue()), top=int(track.TopLayer()), bottom=int(track.BottomLayer()),
                   via_type=int(track.GetViaType()), sizes=[[int(layer), int(track.GetWidth(layer))] for layer in track.GetLayerSet().Seq()])
    if isinstance(track, pcbnew.PCB_ARC):
        row["mid"] = point(track.GetMid())
    if include_identity:
        row.update(uuid=track.m_Uuid.AsString(), locked=track.IsLocked())
    return row


def snapshot(board, protected=()):
    return dict(pads=pad_records(board), footprints=footprint_records(board),
                fixed=sorted([track_record(track) for track in board.GetTracks() if track.IsLocked() or track.m_Uuid.AsString() in protected],
                             key=lambda row: row["uuid"]))


def check_input(board, expected):
    native = pad_records(board)
    remaining = set(range(len(native)))
    for pad in expected["pads"]:
        name = re.sub(r"@\d+$", "", pad["name"])
        candidates = [i for i in remaining if native[i]["ref"] + "-" + native[i]["pin"] == name]
        if not candidates:
            raise ValueError(f"DSN mismatch. Pad {pad['name']} is missing from the KiCad board")
        x, y = pad["position"]
        matched = [i for i in candidates if math.dist(native[i]["position"], [pcbnew.FromMM(x), pcbnew.FromMM(-y)]) <= 2000]
        if not matched:
            raise ValueError(f"DSN mismatch. Pad {pad['name']} has a different position on the KiCad board")
        matched = [i for i in matched if native[i]["net"] == pad["net"]]
        if not matched:
            raise ValueError(f"DSN mismatch. Pad {pad['name']} belongs to a different net on the KiCad board")
        remaining.remove(matched[0])
    if remaining:
        pad = native[min(remaining)]
        raise ValueError(f"KiCad pad {pad['ref']}-{pad['pin']} is missing from the DSN")
    positions = {fp.GetReference(): fp for fp in board.GetFootprints()}
    for component in expected.get("components", []):
        footprint = positions.get(component["ref"])
        if footprint is None:
            raise ValueError(f"Component {component['ref']} is missing from the KiCad board")
        x, y = component["position"]
        if math.dist(point(footprint.GetPosition()), [pcbnew.FromMM(x), pcbnew.FromMM(-y)]) > 2000:
            raise ValueError(f"Component {component['ref']} moved after DSN export")
        # Rotation/side are compared between two DSNs by the caller. Their
        # backside convention differs from pcbnew's footprint-local angle.


def layer_ids(board):
    found = {}
    for layer in board.GetEnabledLayers().Seq():
        if pcbnew.IsCopperLayer(layer):
            found[board.GetLayerName(layer)] = int(layer)
            found[board.GetStandardLayerName(layer)] = int(layer)
    return found


def add_zones(board, payload):
    layers = layer_ids(board)
    added = []
    for region in payload["regions"]:
        if region["layer"] not in layers:
            raise ValueError(f"Layer {region['layer']} is missing from the KiCad board")
        net = board.FindNet(region["net"])
        if net is None or net.GetNetCode() <= 0:
            raise ValueError(f"Net {region['net']} is missing from the KiCad board")
        zone = pcbnew.ZONE(board)
        zone.SetLayer(layers[region["layer"]])
        zone.SetNet(net)
        zone.SetAssignedPriority(region["priority"])
        zone.SetLocalClearance(pcbnew.FromMM(payload["rules"]["clearance"]))
        zone.SetMinThickness(pcbnew.FromMM(payload["rules"]["minimum_fill_width"]))
        zone.SetThermalReliefGap(pcbnew.FromMM(payload["rules"]["clearance"]))
        zone.SetThermalReliefSpokeWidth(pcbnew.FromMM(payload["rules"]["trace_width"]))
        zone.SetPadConnection(pcbnew.ZONE_CONNECTION_THERMAL if region["connection"] == "thermal" else pcbnew.ZONE_CONNECTION_FULL)
        shape = zone.Outline()
        outline = shape.NewOutline()
        for x, y in region["outline"]:
            shape.Append(pcbnew.FromMM(x), pcbnew.FromMM(-y), outline, -1)
        for ring in region["holes"]:
            hole = shape.NewHole(outline)
            for x, y in ring:
                shape.Append(pcbnew.FromMM(x), pcbnew.FromMM(-y), outline, hole)
        board.Add(zone)
        added.append(zone.m_Uuid.AsString())
    return added


def verify_snapshot(board, original):
    current = snapshot(board, [row["uuid"] for row in original["fixed"]])
    for key in ("pads", "footprints", "fixed"):
        if current[key] != original[key]:
            raise ValueError(f"Native import changed protected geometry in {key}")


def policy_issues(board, policies):
    aliases = layer_ids(board)
    constraints = {aliases[row["layer"]]: row for row in policies if row["layer"] in aliases}
    issues = []
    for item in list(board.GetTracks()) + list(board.Zones()):
        if isinstance(item, pcbnew.PCB_VIA):
            continue
        is_zone = isinstance(item, pcbnew.ZONE)
        for layer in item.GetLayerSet().Seq():
            policy = constraints.get(int(layer))
            if not policy:
                continue
            net, allowed = item.GetNetname(), policy["allowed"]
            forbidden = net in policy["forbidden"] or (allowed is not None and net not in allowed)
            if is_zone and allowed == []:  # blocked means no new traces, while explicit planes remain possible
                forbidden = net in policy["forbidden"]
            if forbidden:
                issues.append(dict(uuid=item.m_Uuid.AsString(), net=net, layer=board.GetLayerName(layer),
                                   kind="zone" if is_zone else "track", reason="layer_policy"))
    return issues


def pad_clearances(board, requested):
    changed = []
    for footprint in board.GetFootprints():
        for pad in footprint.Pads():
            name = footprint.GetReference() + "-" + pad.GetNumber()
            value = requested.get(name)
            if value is None:
                continue
            before = pad.GetLocalClearance()
            # KiCad 10 returns an optional; absent means inherit the net class.
            before = int(before or 0)
            after = max(before, pcbnew.FromMM(value))
            if after != before:
                pad.SetLocalClearance(after)
                changed.append(dict(pad=name, before_mm=pcbnew.ToMM(before), after_mm=pcbnew.ToMM(after)))
    return changed


def mask_apertures(board):
    apertures = []
    for footprint in board.GetFootprints():
        for pad in footprint.Pads():
            for mask, copper in ((pcbnew.F_Mask, pcbnew.F_Cu), (pcbnew.B_Mask, pcbnew.B_Cu)):
                if not pad.IsOnLayer(mask):
                    continue
                polygons = pcbnew.SHAPE_POLY_SET()
                pad.TransformShapeToPolygon(polygons, copper, pad.GetSolderMaskExpansion(copper),
                                            pcbnew.FromMM(.001), pcbnew.ERROR_OUTSIDE)
                def ring(chain):
                    return [[pcbnew.ToMM(chain.CPoint(i).x), -pcbnew.ToMM(chain.CPoint(i).y)] for i in range(chain.PointCount())]
                for index in range(polygons.OutlineCount()):
                    apertures.append(dict(pad=footprint.GetReference() + "-" + pad.GetNumber(), net=pad.GetNetname(),
                        layer=board.GetLayerName(copper), outline=ring(polygons.COutline(index)),
                        holes=[ring(polygons.CHole(index, hole)) for hole in range(polygons.HoleCount(index))]))
    return apertures


def native_connectivity(board, expected):
    """Ask KiCad for each PAD's physical cluster, never union zone parents.

    GetConnectedItems searches CN clusters (filled islands remain separate).
    Querying a zone as the seed would aggregate its disconnected islands;
    only PAD seeds and PAD members are used here.
    """
    check_input(board, expected)
    pads = [pad for fp in board.GetFootprints() for pad in fp.Pads()
            if pad.GetNumber() and any(pcbnew.IsCopperLayer(layer) for layer in pad.GetLayerSet().Seq())]
    unused = {pad.m_Uuid.AsString(): pad for pad in pads}
    terminals = {}
    for row in expected["pads"]:
        name = re.sub(r"@\d+$", "", row["name"])
        x, y = row["position"]
        matches = [pad for pad in unused.values() if pad.GetParentFootprint().GetReference() + "-" + pad.GetNumber() == name
                   and pad.GetNetname() == row["net"]
                   and math.dist(point(pad.GetPosition()), [pcbnew.FromMM(x), pcbnew.FromMM(-y)]) <= 2000]
        if len(matches) != 1:
            raise ValueError(f"Ambiguous native identifier for terminal {row['name']}")
        pad = matches[0]
        uuid = pad.m_Uuid.AsString()
        unused.pop(uuid)
        if row["net"]:
            terminals[uuid] = dict(id=row["pad_id"], uuid=uuid, net=row["net"], name=row["name"])
    if not board.BuildConnectivity():
        raise ValueError("KiCad could not build the connectivity graph for the filled board")
    connectivity = board.GetConnectivity()
    objects = {pad.m_Uuid.AsString(): pad for pad in pads}
    remaining, groups = set(terminals), []
    while remaining:
        seed = min(remaining)
        native = connectivity.GetConnectedItems(objects[seed])
        connected = {item.m_Uuid.AsString() for item in native if item.Type() == pcbnew.PCB_PAD_T}
        connected.add(seed)  # Native singletons must remain in the denominator.
        members = connected & terminals.keys()
        if any(terminals[uuid]["net"] != terminals[seed]["net"] for uuid in members):
            raise ValueError("The native connectivity graph joined terminals on different nets")
        if not members <= remaining:
            raise ValueError("The native connectivity graph returned overlapping terminal groups")
        remaining.difference_update(members)
        groups.append(dict(net=terminals[seed]["net"], terminals=sorted(terminals[uuid]["id"] for uuid in members)))
    return dict(method="KiCad CONNECTIVITY_DATA.GetConnectedItems(PAD), filled native CN clusters",
                partitions=sorted(groups, key=lambda row: (row["net"], row["terminals"])),
                terminals=sorted(terminals.values(), key=lambda row: row["id"]),
                unconnected_count=int(connectivity.GetUnconnectedCount(False)))


def main(payload):
    board = pcbnew.LoadBoard(payload["board"])
    if board is None:
        raise ValueError("Could not open the board copy in KiCad")
    if payload["action"] == "preflight":
        if not pcbnew.ExportSpecctraDSN(board, payload["dsn"]):
            raise ValueError("KiCad could not export the board copy to DSN for verification")
        return dict(version=pcbnew.GetBuildVersion())
    if payload["action"] == "import":
        check_input(board, payload["expected"])
        original = snapshot(board, payload.get("protected_ids", []))
        for track in board.GetTracks():
            if track.m_Uuid.AsString() in payload.get("protected_ids", []):
                track.SetLocked(True)
        if not pcbnew.ImportSpecctraSES(board, payload["ses"]):
            raise ValueError("KiCad rejected the SES import")
        old_lock = {row["uuid"]: row["locked"] for row in original["fixed"]}
        for track in board.GetTracks():
            if track.m_Uuid.AsString() in old_lock:
                track.SetLocked(old_lock[track.m_Uuid.AsString()])
        # KiCad retains locked copper. Re-inserting Duplicate() objects with
        # the same UUID corrupts their ownership in KiCad 10's Python binding.
        # Verify the native objects directly and reject an unexpected loss.
        verify_snapshot(board, original)
        changes = pad_clearances(board, payload.get("pad_clearances", {}))
        added = add_zones(board, payload)
        verify_snapshot(board, original)
        if not pcbnew.SaveBoard(payload["board"], board):
            raise ValueError("KiCad could not save the imported copy")
        reloaded = pcbnew.LoadBoard(payload["board"])
        verify_snapshot(reloaded, original)
        return dict(version=pcbnew.GetBuildVersion(), snapshot=original, added_zones=added,
                    pad_geometry_preserved=True, fixed_copper_preserved=True, pad_rule_changes=changes)
    if payload["action"] == "verify":
        verify_snapshot(board, payload["snapshot"])
        zones = []
        for zone in board.Zones():
            filled = [board.GetLayerName(layer) for layer in zone.GetLayerSet().Seq() if zone.HasFilledPolysForLayer(layer)]
            zones.append(dict(uuid=zone.m_Uuid.AsString(), net=zone.GetNetname(), filled_layers=filled,
                              filled=zone.IsFilled(), area_mm2=zone.GetFilledArea() / 1e12))
        result = dict(version=pcbnew.GetBuildVersion(), zones=zones, pad_geometry_preserved=True, fixed_copper_preserved=True,
                      policy_violations=policy_issues(board, payload.get("policies", [])), mask_apertures=mask_apertures(board))
        if payload.get("proof_expected"):
            result["native_connectivity"] = native_connectivity(board, payload["proof_expected"])
        return result
    if payload["action"] == "connectivity":
        return dict(version=pcbnew.GetBuildVersion(), native_connectivity=native_connectivity(board, payload["expected"]))
    raise ValueError("Unknown native operation")


if __name__ == "__main__":
    try:
        request = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
        response = main(request)
        response["ok"] = True
    except Exception as error:
        response = dict(ok=False, error=f"{type(error).__name__}: {error}", trace=traceback.format_exc())
        print(response["trace"], file=sys.stderr)
    Path(sys.argv[2]).write_text(json.dumps(response, indent=2, ensure_ascii=False), encoding="utf-8")
    sys.exit(0 if response["ok"] else 2)
