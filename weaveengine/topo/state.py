"""Topological state (design section 7): ordered wires per gate, corner counts per triangle."""
import math

import numpy as np

from weaveengine.topo.planar_map import PlanarMap

# A step is (edge_id, tri_id, corner_k, slot): the wire crossed ``edge_id`` at
# position ``slot`` after traversing ``tri_id``, cutting off its local corner
# ``corner_k``. The first step (the start terminal) has tri_id = corner_k = -1.
Step = tuple[int, int, int, int]


class TopoState:
    def __new__(cls, planar_map=None):
        if cls is TopoState and getattr(planar_map, "core_backend", "python") == "rust":
            from weaveengine.topo.rust_state import RustTopoState
            return super().__new__(RustTopoState)
        return super().__new__(cls)

    def __init__(self, planar_map: PlanarMap):
        self.gate_order: list[list[int]] = [[] for _ in range(planar_map.num_edges)]
        self.corner_cnt: list[list[int]] = [[0, 0, 0] for _ in range(planar_map.num_triangles)]
        self.wire_path: dict[int, list[Step]] = {}
        self.load = np.zeros(planar_map.num_edges)
        self.count = np.zeros(planar_map.num_edges, dtype=np.int32)
        self.corner = np.zeros((planar_map.num_triangles, 3), dtype=np.int32)
        self.stamp = np.zeros(planar_map.num_edges, dtype=np.int64)
        self._init_common(planar_map)

    def _init_common(self, planar_map):
        self.map = planar_map
        # Capacity in units of the base pitch, un-floored: width / pitch + 1.
        # A base-width wire weighs 1, a wider one 1 + extra width / pitch, so
        # "load + weight <= cap" is the floor(w / (t + s)) + 1 rule of 6.3 for
        # uniform wires and stays correct for mixed widths. It is an estimate;
        # DRC feedback may lower it, so the working copy lives here.
        self.cap = np.where(planar_map.edge_kind == 1, 0.0, planar_map.edge_width / planar_map.pitch + 1.0)
        self.weight: dict[int, float] = {}
        # Wires of one net side by side on a gate are one trace there (11):
        # they take the room of one. The net of each wire (-1: of no net), and
        # the wires of each net that are in.
        self.net: dict[int, int] = {}
        self.by_net: dict[int, set[int]] = {}
        self.hist = np.zeros(planar_map.num_edges)
        self.epoch = 0  # counts the times a wire has come or gone: what was worked out from the wires holds while it stands

    def resize(self) -> None:
        """Brings every table up to the map's present size (the map has gained
        room for via sites; it never shrinks). New gates and triangles start empty."""
        m = self.map
        edges, tris = m.num_edges - len(self.gate_order), m.num_triangles - len(self.corner_cnt)
        if edges > 0:
            first = len(self.gate_order)
            self.gate_order += [[] for _ in range(edges)]
            self._resize_prices(first)
            self.load = np.concatenate([self.load, np.zeros(edges)])
            self.count = np.concatenate([self.count, np.zeros(edges, dtype=np.int32)])
            self.stamp = np.concatenate([self.stamp, np.zeros(edges, dtype=np.int64)])
        if tris > 0:
            self.corner_cnt += [[0, 0, 0] for _ in range(tris)]
            self.corner = np.concatenate([self.corner, np.zeros((tris, 3), dtype=np.int32)])

    def _resize_prices(self, first):
        m = self.map
        if first < m.num_edges:
            cap = np.where(m.edge_kind[first:] == 1, 0.0, m.edge_width[first:] / m.pitch + 1.0)
            self.cap = np.concatenate([self.cap, cap])
            self.hist = np.concatenate([self.hist, np.zeros(m.num_edges - first)])

    def _set_gate(self, edge, row):
        self.gate_order[edge][:] = row

    def _put_gate(self, edge, slot, wire):
        row = self.gate_order[edge]
        row.insert(slot, wire)
        self.stamp[edge] = self.epoch
        return row

    def _take_gate(self, edge, wire):
        row = self.gate_order[edge]
        pos = row.index(wire)
        del row[pos]
        self.stamp[edge] = self.epoch
        return pos, row

    def _set_load(self, edge, load):
        self.load[edge] = load

    def _set_corner(self, tri, row):
        self.corner_cnt[tri][:] = row
        self.corner[tri] = row

    def _bump_corner(self, tri, k, delta):
        self.corner_cnt[tri][k] += delta
        self.corner[tri, k] += delta

    def _remember_wire(self, wire):
        pass

    def usage(self, edge_id: int) -> int:
        return len(self.gate_order[edge_id])

    def tally(self, edge_id: int, row=None) -> float:
        """The load on a gate, from the wires on it: every run of neighbours of
        one net counts once, as its widest wire. A run at an end of the gate
        that is a via of its own net counts nothing: there it is the via's
        copper, inside the room the via keeps clear (12.2)."""
        row = self.gate_order[edge_id] if row is None else row
        runs, last = [], -1
        for w in row:
            net = self.net.get(w, -1)
            if net < 0 or net != last:
                runs.append(0.0)
            runs[-1] = max(runs[-1], self.weight[w])
            last = net
        vias = self.map.__dict__.get("_site_of_vertex")
        if vias and runs:
            u, v = self.map.edge_v_list[edge_id]
            if v in vias and vias[v].net >= 0 and vias[v].net == self.net.get(row[-1], -1):
                runs.pop()
            if runs and u in vias and vias[u].net >= 0 and vias[u].net == self.net.get(row[0], -1):
                runs[0] = 0.0
        return sum(runs)

    def path_array(self, wire):
        """The recorded steps. The native implementation returns an int32 array."""
        return self.wire_path[wire]

    def path_gates(self, wire):
        return (step[0] for step in self.wire_path[wire])

    def path_endpoints(self, wire):
        steps = self.wire_path[wire]
        return steps[0][0], steps[-1][0]

    def path_slots(self, wire, exclude=()):
        def slot(edge):
            row = self.gate_order[edge]
            end = row.index(wire)
            return sum(1 for other in row[:end] if other not in exclude) if exclude else end
        return [(e, t, k, slot(e)) for e, t, k, _ in self.wire_path[wire]]

    def _net_gates(self, net):
        return {edge for wire in self.by_net.get(net, ()) for edge in self.path_gates(wire)}

    def beside(self, net: int) -> dict[int, tuple[int, ...]]:
        """Gate -> insertion positions beside copper of ``net``, without masks.
        A wire put in at place p has a wire of the net as its neighbour,
        or lies against a via of the net."""
        places: dict[int, list[int]] = {}
        gates = self._net_gates(net)
        for e in gates:
            row, previous = [], False
            for p, wire in enumerate(self.gate_order[e]):
                mine = self.net.get(wire, -1) == net
                if mine:
                    if not previous:
                        row.append(p)
                    row.append(p + 1)
                previous = mine
            places[e] = row
        for site in self.map.sites.values():
            if site.net == net:
                for e in site.spokes:
                    for end, v in enumerate(self.map.edge_v_list[e]):
                        if v in site.verts:
                            row = places.setdefault(e, [])
                            position = len(self.gate_order[e]) if end else 0
                            if not row or position not in (row[0], row[-1]):
                                if end:
                                    row.append(position)
                                else:
                                    row.insert(0, position)
        return {e: tuple(row) for e, row in places.items()}

    def overflow(self, edge_id: int) -> int:
        """Whole base-width wires by which the gate is over capacity."""
        # A via reservation or DRC feedback can leave a negative capacity.
        # Keep it for admission, but there is no traffic to evict on an empty gate.
        used = self.usage(edge_id)
        if not used and self.load[edge_id] == 0:
            return 0
        if used <= 1 and self.map.edge_kind_list[edge_id] == 2:
            return 0  # a pad edge always lets one trace leave its own pad, however wide
        return max(0, math.ceil(self.load[edge_id] - self.cap[edge_id] - 1e-9))

    def overflowed_gates(self) -> list[int]:
        return [e for e in np.nonzero(self.load > self.cap + 1e-9)[0].tolist()
                if self.overflow(e) > 0]

    def fits(self, edge_id: int, weight: float) -> bool:
        """Whether one more wire of this weight fits on the edge."""
        if not self.usage(edge_id) and self.map.edge_kind_list[edge_id] == 2:
            return True
        return self.load[edge_id] + weight <= self.cap[edge_id] + 1e-9

    def full(self, edge_id: int, extra: float = 0.0) -> bool:
        """No further base-width wire fits (after adding ``extra`` load)."""
        return self.cap[edge_id] - self.load[edge_id] - extra < 1.0 - 1e-9

    def insert(self, wire_id: int, steps: list[Step], weight: float = 1.0, net: int | None = None) -> None:
        """``net`` None: the net this wire had when it was last in (or none)."""
        if wire_id in self.wire_path:
            raise ValueError(f"wire {wire_id} already exists")
        gates = [s[0] for s in steps]
        if len(set(gates)) != len(gates):
            raise ValueError("a path must never cross the same gate twice")
        if not math.isfinite(weight) or weight <= 0:
            raise ValueError("wire weight must be positive and finite")
        for edge_id, tri_id, corner_k, slot in steps:
            if not 0 <= edge_id < len(self.gate_order) or not 0 <= slot <= self.usage(edge_id):
                raise ValueError("invalid gate or insertion slot")
            if tri_id != -1 and not (0 <= tri_id < len(self.corner_cnt) and 0 <= corner_k < 3):
                raise ValueError("invalid triangle or corner")
        self._remember_wire(wire_id)
        self.epoch += 1
        if net is not None:
            self.net[wire_id] = net
        self.weight[wire_id] = weight
        if self.net.get(wire_id, -1) >= 0:
            self.by_net.setdefault(self.net[wire_id], set()).add(wire_id)
        # Slots come from one pre-insertion snapshot; gates are distinct, so
        # the inserts are independent of each other.
        nets, mine = self.net, self.net.get(wire_id, -1)
        vias, edge_v = self.map.__dict__.get("_site_of_vertex") or (), self.map.edge_v_list
        for edge_id, tri_id, corner_k, slot in steps:
            row = self._put_gate(edge_id, slot, wire_id)
            # Its two neighbours: beside one of its own net it joins that run; between two of
            # one net it splits theirs in two (``remove`` has the converse); at a via, the via decides.
            a = nets.get(row[slot - 1], -1) if slot else -1
            b = nets.get(row[slot + 1], -1) if slot + 1 < len(row) else -1
            if ((mine >= 0 and (a == mine or b == mine)) or (a >= 0 and a == b)
                    or (vias and (edge_v[edge_id][0] in vias or edge_v[edge_id][1] in vias))):
                self.load[edge_id] = self.tally(edge_id)
            else:
                self.load[edge_id] += weight
            self.count[edge_id] += 1
            if tri_id >= 0:
                self._bump_corner(tri_id, corner_k, 1)
        self._store_path(wire_id, steps)

    def _store_path(self, wire, steps):
        self.wire_path[wire] = list(steps)

    def _take_path(self, wire):
        return self.wire_path.pop(wire)

    def remove(self, wire_id: int) -> None:
        self._remember_wire(wire_id)
        self.epoch += 1
        self.by_net.get(self.net.get(wire_id, -1), set()).discard(wire_id)
        nets, mine, weight = self.net, self.net.get(wire_id, -1), self.weight[wire_id]
        vias, edge_v = self.map.__dict__.get("_site_of_vertex") or (), self.map.edge_v_list
        for edge_id, tri_id, corner_k, _ in self._take_path(wire_id):
            i, row = self._take_gate(edge_id, wire_id)
            # Its two neighbours now meet. Only if one of them is of its net, or
            # they are of one net themselves, or the gate is at a via, is there a run to count again.
            a = nets.get(row[i - 1], -1) if i else -1
            b = nets.get(row[i], -1) if i < len(row) else -1
            if not row:
                self.load[edge_id] = 0.0
            elif ((mine >= 0 and (a == mine or b == mine)) or (a >= 0 and a == b)
                  or (vias and (edge_v[edge_id][0] in vias or edge_v[edge_id][1] in vias))):
                self.load[edge_id] = self.tally(edge_id)
            else:
                self.load[edge_id] -= weight
            self.count[edge_id] -= 1
            if tri_id >= 0:
                self._bump_corner(tri_id, corner_k, -1)
        del self.weight[wire_id]

    def snapshot(self):
        return self.export()

    def export(self):
        # The nets go too: a snapshot is also restored in another process (a raced
        # variant's parent, a routing gone on from), whose state has never seen these wires.
        return ([list(o) for o in self.gate_order], [list(c) for c in self.corner_cnt],
                {w: list(p) for w, p in self.wire_path.items()}, self.load.copy(), dict(self.weight),
                {w: self.net[w] for w in self.wire_path if w in self.net})

    def export_compact(self):
        order = {edge: list(row) for edge, row in enumerate(self.gate_order) if row}
        paths = {wire: list(path) for wire, path in self.wire_path.items()}
        return order, self.corner.copy(), paths, self.load.copy(), dict(self.weight), {
            wire: self.net[wire] for wire in paths if wire in self.net}

    def restore(self, snap) -> None:
        order, cnt, paths, load, weight, nets = snap
        if isinstance(order, dict):
            order = [order.get(edge, ()) for edge in range(len(load))]
        self.net.update(nets)
        self.epoch += 1
        self.stamp = np.full(len(order), self.epoch, dtype=np.int64)
        self.load, self.weight = load.copy(), dict(weight)
        self.count = np.array([len(o) for o in order], dtype=np.int32)
        self.corner = np.array(cnt, dtype=np.int32).reshape(-1, 3)
        self.gate_order = [list(o) for o in order]
        self.corner_cnt = [list(c) for c in cnt]
        self.wire_path = {w: [tuple(row) for row in p.tolist()] if isinstance(p, np.ndarray) else list(p)
                          for w, p in paths.items()}
        self._rebuild_by_net()

    def _rebuild_by_net(self):
        self.by_net = {}
        for w in self.wire_path:
            if self.net.get(w, -1) >= 0:
                self.by_net.setdefault(self.net[w], set()).add(w)

    def check_invariants(self) -> bool:
        return not self.invariant_errors(limit=1)

    def invariant_errors(self, limit: int = 20) -> list[str]:
        """Section 7.2: around every corner the two adjacent edges agree on the
        nested wires, and every wire on an edge cuts one of its two end corners."""
        errors: list[str] = []
        for net, wires in self.by_net.items():
            for wire in wires:
                if wire not in self.wire_path or self.net.get(wire) != net:
                    errors.append(f"net {net}: orphan or mismatched wire {wire}")
        for wire in self.wire_path:
            net = self.net.get(wire, -1)
            if net >= 0 and wire not in self.by_net.get(net, ()):
                errors.append(f"wire {wire}: missing from net {net}")
        if len(errors) >= limit:
            return errors[:limit]
        m = self.map
        for t in range(m.num_triangles):
            verts, edges, cnt = m.tri_v_list[t], m.tri_e_list[t], self.corner_cnt[t]
            for k in range(3):
                a, b = edges[(k + 1) % 3], edges[(k + 2) % 3]
                if self._near(a, verts[k], cnt[k]) != self._near(b, verts[k], cnt[k]):
                    errors.append(f"triangle {t} corner {k}: edges {a} and {b} disagree")
                opposite = edges[k]
                if self.usage(opposite) != cnt[(k + 1) % 3] + cnt[(k + 2) % 3]:
                    errors.append(f"triangle {t}: usage of edge {opposite} != corner counts at its ends")
                if len(errors) >= limit:
                    return errors
        return errors

    def _near(self, edge_id: int, corner_v: int, count: int) -> list[int]:
        order = self.gate_order[edge_id]
        if corner_v == self.map.edge_v_list[edge_id][0]:
            return order[:count]
        return order[::-1][:count]
