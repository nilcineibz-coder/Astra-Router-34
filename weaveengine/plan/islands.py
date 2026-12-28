"""Estimated EasyEDA copper islands. These are not native CAD validation."""
from collections import defaultdict
from copy import copy

from shapely import union_all
from shapely.geometry import LineString

from weaveengine.plan.fanout import FillGeometry, copper_layers, estimated_fills


def polygons(shape):
    if shape.is_empty:
        return
    if shape.geom_type == "Polygon":
        yield shape
    elif hasattr(shape, "geoms"):
        for part in shape.geoms:
            yield from polygons(part)


def _teardrops(result):
    from weaveengine.io.ses import teardrop_tracks

    if not result.stats.get("teardrops_in_ses", True):
        return
    for wire, shapes in result.teardrops.items():
        if wire not in result.wire_layer:
            continue
        net, layer = result.wire_net[wire], result.wire_layer[wire]
        for polygon in shapes:
            for width, start, end in teardrop_tracks(polygon, result.board.rules.drawn(net)):
                yield LineString([start, end]).buffer(width / 2, quad_segs=16), net, layer


def net_access(result, net, check):
    """Physical pads, vias, traces and live islands for one native recovery window.

    Repour entire affected layers with all their competitors and foreign copper.
    Only the connectivity union, which cannot cross nets, can be limited to one net.
    """
    board = result.board
    layers = {layer for other, layer, _ in board.pours if other == net}
    selected = [i for i, (_, layer, _) in enumerate(board.pours) if layer in layers]
    view = copy(result)
    view.board = copy(board)
    view.board.pours = [board.pours[i] for i in selected]
    if board.pour_order:
        view.board.pour_order = [board.pour_order[i] for i in selected]
    pads = [p for p in board.pads if not p.is_via]
    things = copper_layers(board, result.polylines, result.wire_net, result.wire_layer, _teardrops(result),
                           pads=[*pads, *result.vias], stats=result.stats)
    check()
    geometry = FillGeometry(board, things)
    fills = estimated_fills(view.board, geometry)
    geometry.buffered.clear()
    check()
    islands = [(n, layer, island) for n, layer, shape in fills if n == net for island in polygons(shape)]
    return dict(copper_access(result, net, check, islands), fill_geometry=geometry)


def copper_access(result, net, check, islands=()):
    """Expose real contacts of a single net. Signals need no plane geometry."""
    from weaveengine.execution import copper_connectivity

    board = result.board
    view = copy(result)
    view.board = copy(board)
    view.board.pads = [p for p in board.pads if not p.is_via and p.net_id == net]
    view.board.obstacles = [o for o in board.obstacles if o.net_id == net]
    view.vias = [p for p in result.vias if p.net_id == net]
    view.polylines = {w: path for w, path in result.polylines.items() if result.wire_net[w] == net}
    contacts, vias, traces = [], {}, []
    groups = copper_connectivity(view, plane_islands=islands, island_contacts=contacts,
                                 via_contacts=vias, trace_contacts=traces)
    check()
    return dict(groups=groups, islands=[(*island, part) for island, part in zip(islands, contacts) if part],
                vias=vias, fixed=view.board.obstacles, traces=traces)


def analyze(result, *, access=None):
    """Return terminal partitions and a JSON report of the estimated fill."""
    from weaveengine.execution import connection_counts, copper_connectivity

    board = result.board
    pads = [pad for pad in board.pads if not pad.is_via]
    things = copper_layers(board, result.polylines, result.wire_net, result.wire_layer, _teardrops(result),
                           pads=[*pads, *result.vias], stats=result.stats)
    geometry = FillGeometry(board, things)
    fills = estimated_fills(board, geometry)
    if access is not None and "fill_geometry" in access:
        # The regional caller reuses only the raw copper index for this window.
        geometry.buffered.clear()
        access["fill_geometry"] = geometry
    del geometry
    islands, by_pour = [], []
    for net, layer, shape in fills:
        first = len(islands)
        islands.extend((net, layer, item) for item in polygons(shape))
        by_pour.append(range(first, len(islands)))
    contacts = []
    vias = {} if access is not None else None
    via_planes = copper_connectivity(result, plane_islands=islands, island_contacts=contacts, via_contacts=vias)
    if access is not None:
        access.update(groups=via_planes, islands=[(*island, group) for island, group in zip(islands, contacts) if group],
                      vias=vias)
    by_net = defaultdict(list)
    for pad in pads:
        if pad.net_id >= 0:
            by_net[pad.net_id].append(pad)
    plane_groups = {}
    nets = {}
    layer_names = board.layers + board.unrouted
    for net in sorted({net for net, _, _ in fills} | board.plane_nets):
        selected = [i for i, (n, _, _) in enumerate(islands) if n == net]
        reached = set().union(*(contacts[i] for i in selected))
        groups = frozenset(group for group in via_planes.get(net, ()) if group & reached)
        orphan = [p for p in by_net[net] if p.pad_id not in reached]
        groups |= frozenset(frozenset({p.pad_id}) for p in orphan)
        if net in board.plane_nets:
            plane_groups[net] = groups
        # Several overlapping POURs of one net can describe the same island.
        count = dead = 0
        for layer in set(islands[i][1] for i in selected):
            local = [i for i in selected if islands[i][1] == layer]
            count += sum(1 for _ in polygons(union_all([islands[i][2] for i in local])))
            dead += sum(1 for _ in polygons(union_all([islands[i][2] for i in local if not contacts[i]])))
        nets[board.net_names.get(net, str(net))] = {
            "plane_net": net in board.plane_nets, "pads": len(by_net[net]),
            "islands": count, "dead_islands": dead,
            "connected_pads": len(reached),
            "orphan_pads": [dict(id=p.pad_id, name=p.name, x=p.centre[0], y=p.centre[1]) for p in orphan],
            "components": sorted(map(sorted, groups)),
        }
    pours = [
        dict(id=board.pour_order[i][1] if board.pour_order else i,
             net=board.net_names.get(net, str(net)), layer=layer_names[layer],
             islands=len(by_pour[i]), dead_islands=sum(not contacts[j] for j in by_pour[i]))
        for i, (net, layer, _) in enumerate(fills)
    ]
    trace = {net: groups for net, groups in copper_connectivity(result).items() if net not in board.plane_nets}
    trace_valid, trace_total = connection_counts(trace)
    plane_valid, plane_total = connection_counts(plane_groups)
    return trace | plane_groups, dict(
        scope="estimated_easyeda_repour", nets=nets, pours=pours,
        trace_valid=trace_valid, trace_total=trace_total, plane_valid=plane_valid, plane_total=plane_total,
    )


def pending_components(report):
    """Representatives of the remaining components, including isolated pads."""
    return {name: [group[0] for group in row["components"]]
            for name, row in report["nets"].items() if row["plane_net"] and len(row["components"]) > 1}
