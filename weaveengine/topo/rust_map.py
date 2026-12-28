"""Compact planar map for the Rust backend. Site journals retain value rows."""
import math
from collections.abc import Mapping, Sequence

import numpy as np

from weaveengine import _core
from weaveengine.geom.capacity import edge_width
from weaveengine.topo.planar_map import PlanarMap


class Rows(Sequence):
    """Tuple/scalar access to contiguous storage, including snapshots used in via undo."""
    def __init__(self, array):
        self.array = array
        self.flat = memoryview(array.reshape(-1))
        self.width = array.shape[1] if array.ndim == 2 else 1

    def __len__(self):
        return len(self.array)

    def __getitem__(self, i):
        if isinstance(i, slice):
            return [self[k] for k in range(*i.indices(len(self)))]
        if i < 0:
            i += len(self)
        if i < 0 or i >= len(self):
            raise IndexError(i)
        at = i * self.width
        data = self.flat
        if self.width == 1:
            return data[at]
        if self.width == 2:
            return (data[at], data[at + 1])
        return (data[at], data[at + 1], data[at + 2])

    def __setitem__(self, i, value):
        self.array[i] = value

    def __reduce__(self):
        return (Rows, (self.array,))

    def __eq__(self, other):
        return list(self) == list(other)


class Coordinates(Sequence):
    def __init__(self, x, y):
        self.x, self.y = x, y

    def __len__(self):
        return len(self.x)

    def __getitem__(self, i):
        if isinstance(i, slice):
            return list(zip(self.x[i].tolist(), self.y[i].tolist()))
        return (float(self.x[i]), float(self.y[i]))

    def __setitem__(self, i, xy):
        self.x[i], self.y[i] = xy


class VertexRows(Mapping):
    """Immutable CSR incidence + entries for the mutable via vertices."""
    def __init__(self, starts, items):
        self.starts, self.incident = starts, items
        self.extra = {}

    def __getitem__(self, v):
        if 0 <= v < len(self.starts) - 1:
            a, b = self.starts[v:v+2]
            if a != b:
                return self.incident[a:b].tolist()
        return self.extra[v]

    def __setitem__(self, v, row):
        self.extra[v] = row

    def __delitem__(self, v):
        del self.extra[v]

    def __iter__(self):
        yield from np.flatnonzero(np.diff(self.starts)).tolist()
        yield from self.extra

    def __len__(self):
        return int(np.count_nonzero(np.diff(self.starts))) + len(self.extra)


class Neighbors(Mapping):
    def __init__(self, n, raw):
        self.pairs = _core.neighbors(n, raw).reshape(-1, 2)
        self.extra = {}

    def __setitem__(self, v, row):
        self.extra[v] = row

    def __delitem__(self, v):
        del self.extra[v]

    def __getitem__(self, v):
        if v in self.extra:
            return self.extra[v]
        if 0 <= v < len(self.pairs):
            a, b = self.pairs[v]
            if a >= 0:
                return int(a), int(b)
        raise KeyError(v)

    def __iter__(self):
        yield from np.flatnonzero(self.pairs[:, 0] >= 0).tolist()
        yield from self.extra

    def __len__(self):
        return int(np.count_nonzero(self.pairs[:, 0] >= 0)) + len(self.extra)


def ids(values):
    if len(values) and (np.min(values) < -(1 << 31) or np.max(values) >= (1 << 31)):
        raise OverflowError("map index outside signed 32-bit range")
    return np.ascontiguousarray(values, dtype=np.int32)


def assemble(verts, tris, v_obs, segs, pitch, obs_geom, extra):
    tris, v_obs = ids(tris), ids(v_obs)
    fields = _core.assemble(tris, segs, len(verts))
    for name, width in (("tri_e", 3), ("tri_n", 3), ("edge_v", 2), ("edge_t", 2)):
        fields[name] = fields[name].reshape(-1, width)
    geometry = _core.edge_geometry(verts, fields["edge_v"])
    lengths = np.hypot(geometry.pop("dx"), geometry.pop("dy"))
    extra["v_nbr"] = Neighbors(len(verts), extra.get("v_nbr", {}))
    widths = (lengths.copy() if obs_geom is None else
              edge_width(verts, fields["edge_v"], lengths, fields["edge_kind"], v_obs, obs_geom))
    return RustMap(tri_v=tris, vx=verts[:, 0].copy(), vy=verts[:, 1].copy(), v_obs=v_obs,
                   edge_len=lengths, edge_mid=geometry["mid"].reshape(-1, 2), edge_width=widths, pitch=pitch,
                   edge_cap=_core.capacity(widths, fields["edge_kind"], pitch), **fields, **extra)


class RustMap(PlanarMap):
    core_backend = "rust"
    _row_fields = ("tri_v", "tri_e", "edge_v", "edge_t", "edge_mid", "edge_len", "edge_cap",
                   "edge_kind", "edge_owner", "v_obs")

    def _bind_views(self):
        for name in self._row_fields:
            setattr(self, name + "_list", Rows(getattr(self, name)))
        self.vxy = Coordinates(self.vx, self.vy)
        self.tri_cen = Rows(self._centres)
        self._mesh = (self.tri_v, self.tri_e, self.edge_v, self.edge_t, self.edge_kind, self.edge_mid)

    def __post_init__(self):
        self.num_vertices, self.num_triangles, self.num_edges = len(self.vx), len(self.tri_v), len(self.edge_v)
        self._centres = _core.centres(self.tri_v, self.vx, self.vy).reshape(-1, 2)
        self._bind_views()
        incidence = _core.terminals(self.edge_v, self.edge_kind, self.edge_owner, self.num_vertices)
        self.vertex_terminals = VertexRows(incidence["starts"], incidence["items"])
        self.pad_edges = {pad: Rows(edges) for pad, edges in incidence["pads"].items()}
        self.pad_radius, self.pad_obs = {}, {}
        for pad, edges in incidence["pads"].items():
            first = edges[0]
            cx, cy = self.pad_centre.setdefault(pad, self.edge_mid_list[first])
            self.pad_radius[pad] = _core.radius(edges, self.edge_v, self.vx, self.vy, (cx, cy))
            self.pad_obs[pad] = int(self.v_obs[self.edge_v[first, 0]])
        self.sites, self.exit_window = {}, {}
        self._build_transitions()

    _indices = ("tri_v", "tri_n", "tri_e", "edge_v", "edge_t", "edge_cap", "edge_kind", "edge_owner", "v_obs")
    _geometry = ("vx", "vy", "edge_len", "edge_mid", "edge_width", "_centres")

    def freeze(self):
        self._base = _core.FrozenMap({k: getattr(self, k) for k in self._indices},
                                     {k: getattr(self, k) for k in self._geometry})
        self.__dict__.update(self._base.views())
        self._bind_views()

    def writable_for_flip(self):
        # A flip can occur before any site has grown the working arrays.
        for name in (*self._indices, *self._geometry):
            array = getattr(self, name)
            if not array.flags.writeable:
                setattr(self, name, array.copy())
        self.__dict__.pop("_base", None)
        self._bind_views()

    def extend_views(self):
        self.__dict__.pop("_base", None)
        self._centres = np.concatenate((self._centres, np.zeros((5, 2))))
        self._bind_views()

    def write_triangle(self, t, vertices, edges, neighbors, centre):
        _core.write_triangle((self.tri_v, self.tri_e, self.tri_n, self._centres),
                             t, vertices, edges, neighbors, centre)

    def write_edge(self, e, ends, adjacent, length, mid, kind, owner, cap, width):
        fields = (self.edge_v, self.edge_t, self.edge_len, self.edge_mid,
                  self.edge_kind, self.edge_owner, self.edge_cap, self.edge_width)
        _core.write_edge(fields, e, ends, adjacent, length, mid, kind, owner, cap, width)

    def transitions(self, h):
        return tuple(_core.transitions(self._mesh, self.length_cost, h))

    def update_tables(self, tables, half_edges):
        full = isinstance(half_edges, range) and half_edges == range(2*self.num_edges)
        subset = None if full else np.asarray(half_edges, dtype=np.int32)
        _core.update(self._mesh, self.length_cost, subset, tables.tr, tables.length, tables.n)

    def locate(self, pts):
        if "_grid_spec" not in self.__dict__:
            x, y, x1, y1 = self.free_space.free.bounds
            cell = max(x1-x, y1-y, 1e-6) / max(16., math.sqrt(2.*self.num_triangles))
            self._grid_spec = x, y, cell, int((x1-x)/cell)+1, int((y1-y)/cell)+1
        if self.moved or "_native_grid" not in self.__dict__:
            self._native_grid = _core.Grid(self.tri_v, self.vx, self.vy, self._grid_spec)
            self.moved = False
        return self._native_grid.locate(self.tri_v, self.vx, self.vy, np.asarray(pts, dtype=np.float64))

    def __getstate__(self):
        state = vars(self).copy()
        state["_was_frozen"] = state.pop("_base", None) is not None
        for key in (*[s + "_list" for s in self._row_fields], "vxy", "tri_cen", "_mesh", "_native_grid"):
            state.pop(key, None)
        return state

    def __setstate__(self, state):
        frozen = state.pop("_was_frozen", False)
        self.__dict__.update(state)
        if frozen:
            self.freeze()
        else:
            self._bind_views()

