"""One-way MCP picture. Packing a checkpoint never imports Qt or changes the design.

Only numeric drawing primitives and labels cross the process boundary. In particular
an incoming frame can neither open a project nor instantiate an editor/checkpoint.
"""
from math import isfinite


def _line(points):
    return [[float(x), float(y)] for x, y in points]


def _rings(polygon):
    return [_line(ring.coords) for ring in (polygon.exterior, *polygon.interiors)]


def _layers(item):
    return None if item.layers is None else sorted(map(int, item.layers))


def _via(v):
    return [int(v.pad_id), int(v.net_id), float(v.radius or 0), float(v.drill or 0), _layers(v)]


def _copper(result):
    from weaveengine.board import drawn_width
    wires, ids, widths, drops = [], [], [], []
    for w, pts in result.polylines.items():
        layer, net = int(result.wire_layer[w]), int(result.wire_net[w])
        ids.append(int(w))
        wires.append([layer, net, _line(pts)])
        widths.append(float(drawn_width(result.board, net, w, result.stats)))
        drops.extend([layer, _line(drop[:5])] for drop in result.teardrops.get(w, ()))
    return dict(wires=wires, ids=ids, widths=widths, drops=drops,
                vias=_line(v.centre for v in result.vias), via_info=[_via(v) for v in result.vias])


def pack_base(checkpoint, *, include_prior=True):
    """Create the static picture once. A new search preserves prior copper as fixed."""
    design, result = checkpoint[:2]
    b, rules = result.board, result.board.rules
    pads = [[int(p.pad_id), int(p.net_id), str(p.name), _layers(p), list(map(float, p.centre)),
             _line(p.shape.exterior.coords)] for p in b.pads if not p.is_via]
    parts = [[str(c.reference), str(c.value or ""), str(c.footprint or ""), str(c.side),
              float(c.x), float(c.y), float(c.rotation), [_line(line) for line in c.outlines if len(line)],
              list(map(int, c.pads))] for c in b.components]
    obstacles = []
    for o in b.obstacles:
        kind = "via" if o.via else "copper" if o.copper or o.net_id >= 0 else "keepout"
        for shape in getattr(o.shape, "geoms", [o.shape]):
            if not shape.is_empty and shape.geom_type == "Polygon":
                obstacles.append([kind, _layers(o), int(o.net_id), _rings(shape)])
    no_via = [_rings(part) for area in b.no_via for part in getattr(area, "geoms", [area])
              if not part.is_empty and part.geom_type == "Polygon"]
    return dict(layers=[str(v) for v in (*b.layers, *b.unrouted)], bounds=list(b.outline.bounds),
                outline=_rings(b.outline), pads=pads, components=parts,
                obstacles=obstacles, no_via=no_via,
                nets=[[int(i), str(name)] for i, name in {**b.net_names, **design.net_names}.items()],
                rules=[float(rules.trace_width), float(rules.via_diameter), float(rules.via_drill),
                       [[int(i), float(rules.drawn(i))] for i in rules.net_width.keys() | rules.net_drawn.keys()]],
                prior=_copper(result) if include_prior else {})


def pack_frame(checkpoint, previous=None):
    """Editable copper and actual pending endpoints. Keep a move distinct from two edits."""
    result = checkpoint[1]
    centres = {p.pad_id: p.centre for p in result.board.pads if not p.is_via}
    pending = []
    for key in result.unrouted:
        c = result.connections[key]
        if c.src in centres and c.dst in centres:
            pending.append(_line([centres[c.src], centres[c.dst]]))
    frame = dict(_copper(result), open=pending, changed=[], removed=[], changed_vias=[],
                 removed_vias=[], delta_wires=0, delta_vias=0, rough=False, complete=True)
    if previous is None:
        return frame
    # Reimporting a search changes IDs. Its old wires are now static obstacles.
    old = previous[1]
    if len(old.board.obstacles) != len(result.board.obstacles):
        frame.update(changed=list(frame["wires"]), changed_vias=list(frame["vias"]),
                     delta_wires=len(frame["wires"]), delta_vias=len(frame["vias"]))
        return frame
    before = _copper(old)

    def diff(ids, objects, details, added, removed, count):
        def items(d):
            return {key: (obj, info) for key, obj, info in zip(d[ids], d[objects], d[details])}
        a, b = items(before), items(frame)
        for key in sorted(a.keys() | b.keys()):
            if a.get(key) != b.get(key):
                frame[count] += 1
                if key in a:
                    frame[removed].append(a[key][0])
                if key in b:
                    frame[added].append(b[key][0])

    for data in (before, frame):
        data["via_ids"] = [v[0] for v in data["via_info"]]
    diff("ids", "wires", "widths", "changed", "removed", "delta_wires")
    diff("via_ids", "vias", "via_info", "changed_vias", "removed_vias", "delta_vias")
    del frame["via_ids"]
    return frame


def create_canvas():
    from weaveengine.app import BoardView

    class LiveBoardView(BoardView):
        def set_layer_visible(self, layer, on):
            if self.board is None or layer not in self.visible:
                return
            super().set_layer_visible(layer, on)
            self._sync_areas()

        def _sync_areas(self):
            for item, layers in self.areas:
                item.setVisible(any(self.visible.get(i, False) for i in layers))

        def show_routing(self, *args, **kwargs):
            # BoardView itself calls this on layer changes, with its cached frame.
            super().show_routing(*args, **kwargs)
            if self.last is not None:
                _decorate(self)

        def pick(self, x, y):
            from weaveengine.board import Pad
            if self.board is not None and any(self.visible.values()):
                for (cx, cy), (key, net, radius, _, layers) in self.via_list:
                    r = radius or self.board.rules.via_diameter / 2
                    if (x - cx)**2 + (y - cy)**2 <= r*r:
                        p = Pad.circle(key, cx, cy, r, net, is_via=True,
                                       layers=None if layers is None else frozenset(layers))
                        if self._pad_shown(p):
                            return dict(kind="via", name=f"Via {key}" if key >= 0 else "Via",
                                        net=self.board.net_names.get(net, ""), pad=p,
                                        outline=[list(p.shape.exterior.coords)])
            return super().pick(x, y)

    return LiveBoardView()


def _points(line, minimum=0):
    if len(line) < minimum or not all(isfinite(x) and isfinite(y) for x, y in line):
        raise ValueError("Missing or invalid preview geometry.")
    return line


def set_base(view, data, *, keep_view=True):
    """Construct a standalone display Board. Never read paths or use a live board."""
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtGui import QBrush, QColor, QPainterPath, QPen, QPolygonF
    from shapely.geometry import Polygon
    from weaveengine.app import LAYER_COLORS
    from weaveengine.board import Board, Component, Pad, Rules

    def polygon(rings):
        return Polygon(_points(rings[0], 3), [_points(line, 3) for line in rings[1:]])

    layers = list(data["layers"])
    if not layers or not all(isinstance(name, str) for name in layers):
        raise ValueError("Invalid layers in the preview.")
    width, diameter, drill, widths = data["rules"]
    board = Board(polygon(data["outline"]), Rules(trace_width=width, via_diameter=diameter,
                  via_drill=drill, net_width=dict(widths)), layers=layers, net_names=dict(data["nets"]))
    for key, net, name, on, centre, outline in data["pads"]:
        if on is not None and (not on or any(i not in range(len(layers)) for i in on)):
            continue
        board.pads.append(Pad(key, net, Polygon(_points(outline, 3)), name,
                              None if on is None else frozenset(on), anchor=tuple(centre)))
    for ref, value, footprint, side, x, y, angle, lines, members in data["components"]:
        board.components.append(Component(str(ref), str(value), str(footprint), str(side), x, y, angle,
                                          [_points(line, 1) for line in lines], members))
    board.no_via = [polygon(rings) for rings in data["no_via"]]
    # Imported copper in a continued search is not a red keepout. Draw its
    # physical contours (with holes) on the actual copper layers.
    areas = []
    for kind, on, net, rings in data["obstacles"]:
        if kind == "via":
            board.pads.append(Pad(-len(board.pads)-1, net, polygon(rings), "Fixed via",
                                  None if on is None else frozenset(on), is_via=True))
            continue
        path = QPainterPath()
        for ring in rings:
            path.addPolygon(QPolygonF([QPointF(x, -y) for x, y in _points(ring, 3)]))
        areas.append((path, kind, range(len(layers)) if on is None else on))

    previous = view.board
    keep_zoom = (keep_view and previous is not None and previous.layers == layers and
                 previous.outline.bounds == board.outline.bounds)
    if keep_zoom:
        transform = view.transform()
        centre = view.mapToScene(view.viewport().rect().center())
        visible = dict(view.visible)
    view.prior = data.get("prior", {})
    view.via_list = []
    view.wire_info = {}
    view.areas = []
    view.set_board(board)
    for path, kind, on in areas:
        if kind == "copper":
            for i in on:
                color = QColor(LAYER_COLORS[i % len(LAYER_COLORS)])
                color.setAlpha(218)
                item = view.scene().addPath(path, QPen(Qt.NoPen), QBrush(color))
                item.setZValue(8 - i / len(layers))
                view.areas.append((item, (i,)))
        else:
            item = view.scene().addPath(path, QPen(QColor("#ff4d4d"), 0, Qt.DashLine),
                                        QBrush(QColor(58, 23, 23, 120)))
            item.setZValue(-5)
            view.areas.append((item, on))
    if keep_zoom:
        view.setTransform(transform)
        view.centerOn(centre)
        view.visible = visible
        for item, pad in view.pad_items:
            item.setVisible(view._pad_shown(pad))
        view._level_of_detail(force=True)
    view._sync_areas()


def _decorate(view):
    """Reapply overlays and the real per-segment widths after filtering layers."""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QBrush, QColor, QPainterPath, QPen
    from weaveengine.app import BACKGROUND
    wires = view.last[0]
    visible = (i for i, (layer, _, pts) in enumerate(wires) if view.visible[layer] and len(pts) >= 2)
    for index, i in enumerate(visible):
        if view.live_widths[i]:
            item, _, color = view.trace_items[index]
            view.trace_items[index] = item, view.live_widths[i], color
    view._level_of_detail(force=True)
    if not any(view.visible.values()):
        return

    def add(path, pen, brush, z):
        if not path.isEmpty():
            item = view.scene().addPath(path, pen, brush)
            item.setZValue(z)
            view.live_items.append(item)

    copper, holes = QPainterPath(), QPainterPath()
    copper.setFillRule(Qt.WindingFill)
    holes.setFillRule(Qt.WindingFill)
    rules = view.board.rules
    for (x, y), (_, _, radius, drill, on) in view.via_list:
        if on is not None and not any(view.visible.get(i) for i in on):
            continue
        r, h = radius or rules.via_diameter / 2, (drill or rules.via_drill) / 2
        copper.addEllipse(x-r, -y-r, 2*r, 2*r)
        holes.addEllipse(x-h, -y-h, 2*h, 2*h)
    add(copper, QPen(Qt.NoPen), QBrush(QColor("#b8c2cc")), 50)
    add(holes, QPen(Qt.NoPen), QBrush(QColor(BACKGROUND)), 51)
    extras = view.diff
    for key, color, style in (("removed", "#ff89a6", Qt.DashLine), ("changed", "#fff2a1", Qt.SolidLine)):
        path = QPainterPath()
        for layer, _, pts in extras.get(key, ()):
            if pts and view.visible.get(layer):
                path.moveTo(pts[0][0], -pts[0][1])
                for x, y in pts[1:]:
                    path.lineTo(x, -y)
        r = rules.via_diameter * .8
        for x, y in extras.get(key + "_vias", ()):
            path.addEllipse(x-r, -y-r, 2*r, 2*r)
        # A thin physical trace all but disappears at full-board scale.
        pen = QPen(QColor(color), 2, style)
        pen.setCosmetic(True)
        add(path, pen, QBrush(Qt.NoBrush), 55)


def show_frame(view, data, show_pending=True, show_changed=True):
    if view.board is None:
        raise ValueError("Load the baseline before showing the preview.")
    wires, drops, info, via_list, widths = [], [], {}, [], []
    for part in ([data] if data.get("complete") else [view.prior, data]):
        ids, sizes = part.get("ids", ()), part.get("widths", ())
        for i, (layer, net, pts) in enumerate(part.get("wires", ())):
            if layer not in view.visible or len(pts) < 2:
                continue
            width = sizes[i] if sizes else None
            if ids:
                info[len(wires)] = {"wire": ids[i], "width": f"{width:g} mm"}
            widths.append(width)
            wires.append((layer, net, _points(pts)))
        drops.extend(part.get("drops", ()))
        details = part.get("via_info", ())
        for i, xy in enumerate(part.get("vias", ())):
            via_list.append((xy, details[i] if details else (-1, -1, 0, 0, None)))
    view.selection = None
    view.highlight(None)
    view.wire_info = info
    view.via_list, view.live_widths = via_list, widths
    view.diff = data if show_changed else {}
    view.show_routing(wires, data.get("open", ()) if show_pending else (), (), drops,
                      rough=bool(data.get("rough")), changed=view.diff.get("changed", ()))
