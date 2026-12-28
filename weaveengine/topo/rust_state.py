"""Python interface for the native topology. The search kernel shares its arrays."""
from collections.abc import Mapping, Sequence
from operator import index

import numpy as np

from weaveengine import _core
from weaveengine.topo.state import TopoState


def _index(key, size):
    i = index(key)
    if i < 0:
        i += size
    if not 0 <= i < size:
        raise IndexError(key)
    return i


class _GateRow(list):
    """A gate read as a list, with write-through for the legacy row operations."""

    def __init__(self, topology, edge):
        super().__init__(topology.gate(edge))
        self.topology, self.edge = topology, edge

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self.topology.set_gate(self.edge, self)

    def reverse(self):
        super().reverse()
        self.topology.set_gate(self.edge, self)

    def clear(self):
        super().clear()
        self.topology.set_gate(self.edge, self)


class _Rows(Sequence):
    def __init__(self, topology, corners=False):
        self.topology, self.corners = topology, corners

    def __len__(self):
        return self.topology.dimensions()[int(self.corners)]

    def __getitem__(self, key):
        if isinstance(key, slice):
            return [self[i] for i in range(*key.indices(len(self)))]
        i = _index(key, len(self))
        return self.topology.corner[i].tolist() if self.corners else _GateRow(self.topology, i)


class _Paths(Mapping):
    def __init__(self, topology, weight, net):
        self.topology, self.weight, self.net = topology, weight, net

    def __len__(self):
        return self.topology.len_paths()

    def __iter__(self):
        return iter(self.topology.keys())

    def __contains__(self, wire):
        return self.topology.has_wire(wire)

    def __getitem__(self, wire):
        steps = self.topology.path(wire)
        if steps is None:
            raise KeyError(wire)
        return steps

    def __setitem__(self, wire, steps):
        self.topology.remember_wire(wire, self.weight.get(wire), self.net.get(wire))
        if isinstance(steps, np.ndarray):
            self.topology.set_path_array(wire, steps, self.weight.get(wire), self.net.get(wire))
        else:
            self.topology.set_path(wire, steps, self.weight.get(wire), self.net.get(wire))

    def pop(self, wire):
        steps = self[wire]
        self.topology.remember_wire(wire, self.weight.get(wire), self.net.get(wire))
        self.topology.del_path(wire)
        return steps


def _portable(value):
    return value


class _Snapshot:
    def __init__(self, owner):
        self.owner = owner
        self.mark = owner._topology.mark()

    def export(self):
        state, mark = self.owner, self.mark
        gates, corners, changed = mark.changes()
        order = [gates[i][0] if i in gates else state._topology.gate(i) for i in range(mark.edges)]
        cnt = [corners[i] if i in corners else state.corner[i].tolist() for i in range(mark.triangles)]
        load = state.load[:mark.edges].copy()
        if len(load) < mark.edges:
            load.resize(mark.edges, refcheck=False)
        for edge, (_, value, _) in gates.items():
            if edge < mark.edges:
                load[edge] = value
        paths = dict(state._topology.ordered_paths())
        weight = dict(state.weight)
        nets = dict(state.net)
        for wire, (path, old_weight, net) in changed.items():
            if path is None:
                paths.pop(wire, None)
            else:
                paths[wire] = path
                weight[wire] = old_weight
                if net is None:
                    nets.pop(wire, None)
                else:
                    nets[wire] = net
        paths = {wire: path[1] for wire, path in sorted(paths.items(), key=lambda item: item[1][0])}
        return order, cnt, paths, load, {w: weight[w] for w in paths}, {w: nets[w] for w in paths if w in nets}

    def __getitem__(self, key):
        return self.export()[key]

    def __len__(self):
        return 6

    def __iter__(self):
        return iter(self.export())

    def __eq__(self, other):
        if self is other:
            return True
        if isinstance(other, _Snapshot):
            other = other.export()
        if not isinstance(other, tuple) or len(other) != 6:
            return NotImplemented
        current = self.export()
        return (current[:3] == other[:3] and current[4:] == other[4:]
                and np.array_equal(current[3], other[3], equal_nan=True))

    def __reduce__(self):
        return _portable, (self.export(),)


class RustTopoState(TopoState):
    def __init__(self, planar_map):
        self._topology = _core.Topology(planar_map.num_edges, planar_map.num_triangles)
        self._init_common(planar_map)
        self._views()

    def _views(self):
        self.gate_order = _Rows(self._topology)
        self.corner_cnt = _Rows(self._topology, corners=True)
        self.wire_path = _Paths(self._topology, self.weight, self.net)

    @property
    def load(self):
        return self._topology.load

    @property
    def count(self):
        return self._topology.count

    @property
    def corner(self):
        return self._topology.corner

    @property
    def stamp(self):
        return self._topology.stamp()

    @property
    def epoch(self):
        return self._topology.epoch

    @epoch.setter
    def epoch(self, value):
        self._topology.epoch = value

    def usage(self, edge_id):
        return self._topology.usage(edge_id)

    def resize(self):
        edges, tris = self._topology.dimensions()
        self._resize_prices(edges)
        self._topology.resize(max(edges, self.map.num_edges), max(tris, self.map.num_triangles))

    def _set_gate(self, edge, row):
        self._topology.set_gate(edge, row)

    def _put_gate(self, edge, slot, wire):
        return self._topology.insert_gate(edge, slot, wire)

    def _take_gate(self, edge, wire):
        return self._topology.remove_gate(edge, wire)

    def _set_load(self, edge, load):
        self._topology.remember_load(edge)
        self.load[edge] = load

    def _set_corner(self, tri, row):
        self._topology.set_corner(tri, row)

    def _bump_corner(self, tri, k, delta):
        self._topology.bump_corner(tri, k, delta)

    def _remember_wire(self, wire):
        self._topology.remember_wire(wire, self.weight.get(wire), self.net.get(wire))

    def path_array(self, wire):
        return self._topology.path_array(wire)

    def path_gates(self, wire):
        return self._topology.path_gates(wire)

    def path_endpoints(self, wire):
        return self._topology.endpoints(wire)

    def path_slots(self, wire, exclude=()):
        return self._topology.path_slots(wire, exclude)

    def _net_gates(self, net):
        return {int(edge) for edge in self._topology.gates_of_wires(tuple(self.by_net.get(net, ())))}

    def _store_path(self, wire, steps):
        self._load_path(wire, steps, self.weight.get(wire), self.net.get(wire))

    def _load_path(self, wire, steps, weight, net):
        if isinstance(steps, np.ndarray):
            self._topology.set_path_array(wire, steps, weight, net)
        else:
            self._topology.set_path(wire, steps, weight, net)

    def _take_path(self, wire):
        return self._topology.take_path_array(wire)

    def snapshot(self):
        return _Snapshot(self)

    def export(self):
        order = self._topology.gate_rows()
        cnt = self.corner.tolist()
        paths = {wire: value[1] for wire, value in self._topology.ordered_paths()}
        return order, cnt, paths, self.load.copy(), dict(self.weight), {w: self.net[w] for w in paths if w in self.net}

    def export_compact(self):
        return self.export_portable(compact=True)

    def export_portable(self, compact=False):
        """Cold snapshots carry arrays. Ordinary export retains the legacy API."""
        if compact:
            order = {int(e): self._topology.gate(int(e)) for e in np.flatnonzero(self.count)}
            corners = self.corner.copy()
        else:
            order, corners = self._topology.gate_rows(), self.corner.tolist()
        paths = dict(self._topology.ordered_path_arrays())
        return (order, corners, paths, self.load.copy(), dict(self.weight),
                {wire: self.net[wire] for wire in paths if wire in self.net})

    def restore(self, snap):
        if isinstance(snap, _Snapshot) and snap.owner is self:
            for wire, present, weight, net in self._topology.changed_wires(snap.mark):
                self._remember_wire(wire)
                if present:
                    self.weight[wire] = weight
                    if net is not None:
                        self.net[wire] = net
                else:
                    self.weight.pop(wire, None)
            self._topology.undo(snap.mark)
        else:
            self._import(snap)
        self._rebuild_by_net()

    def _import(self, snap):
        # A portable snapshot can arrive while a local mark is active (e.g.
        # geometry straightening by a worker inside a checkpoint).
        order, cnt, paths, load, weight, nets = snap
        old_edges, old_tris = self._topology.dimensions()
        for wire in self.wire_path:
            self._remember_wire(wire)
            self._topology.del_path(wire)
        sparse = isinstance(order, dict)
        self._topology.resize(len(load), len(cnt))
        rows = ((e, order.get(e, [])) for e in range(len(load))) if sparse else enumerate(order)
        for e, row in rows:
            if e >= old_edges or row != self._topology.gate(e) or load[e] != self.load[e] or len(row) != self.count[e]:
                self._set_gate(e, row)
                self.load[e], self.count[e] = load[e], len(row)
        for t, row in enumerate(cnt):
            if sparse:
                row = row.tolist()
            if t >= old_tris or row != self.corner[t].tolist():
                self._set_corner(t, row)
        for wire, steps in paths.items():
            self._remember_wire(wire)
            self._load_path(wire, steps, weight.get(wire), nets.get(wire, self.net.get(wire)))
        self.net.update(nets)
        self.weight.clear()
        self.weight.update(weight)
        self._topology.reset_stamps()

    def __getstate__(self):
        attrs = {k: v for k, v in vars(self).items() if k not in ("_topology", "gate_order", "corner_cnt", "wire_path", "_legacy_site_marks")}
        from weaveengine import cold
        snapshot = self.export_portable(compact=bool(cold.directory()))
        return attrs, snapshot, self.epoch, self.stamp

    def __setstate__(self, packed):
        attrs, snapshot, epoch, stamp = packed
        _, cnt, _, load, _, _ = snapshot
        self.__dict__.update(attrs)
        self._topology = _core.Topology(len(load), len(cnt))
        self._views()
        self._import(snapshot)
        self.epoch = epoch
        self._topology.set_stamps(stamp.tolist())
