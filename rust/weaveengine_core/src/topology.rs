//! Mutable topology and first-write undo records. Each live mark retains one
//! old value per touched row; abandoned marks release those records immediately.
use numpy::{ndarray::Array2, PyArray1, PyArray2, PyArrayMethods, PyReadonlyArray2};
use pyo3::{prelude::*, types::PySlice};
use std::collections::{BTreeMap, HashMap};
use std::sync::{Arc, Mutex, Weak};

use crate::site_paths::{self, Path, Step, Wire};
type Gate = (Vec<Wire>, f64, i32);
type PreviousWire = (Option<Path>, Option<f64>, Option<i64>);

#[derive(Clone, Default)]
struct Undo {
    gates: HashMap<usize, Gate>,
    corners: HashMap<usize, [i32; 3]>,
    wires: HashMap<Wire, PreviousWire>,
}

#[pyclass(module = "weaveengine._core")]
pub struct TopologyMark {
    undo: Arc<Mutex<Undo>>,
    #[pyo3(get)]
    edges: usize,
    #[pyo3(get)]
    triangles: usize,
}

#[pymethods]
impl TopologyMark {
    // Used only when exporting an old mark as a portable snapshot.
    fn changes(
        &self,
    ) -> (
        HashMap<usize, Gate>,
        HashMap<usize, [i32; 3]>,
        HashMap<Wire, (Option<(u64, Vec<Step>)>, Option<f64>, Option<i64>)>,
    ) {
        let undo = self.undo.lock().unwrap();
        let wires = undo
            .wires
            .iter()
            .map(|(&w, (path, weight, net))| {
                (
                    w,
                    (
                        path.as_ref()
                            .map(|(id, steps)| (*id, steps.as_ref().clone())),
                        *weight,
                        *net,
                    ),
                )
            })
            .collect();
        (undo.gates.clone(), undo.corners.clone(), wires)
    }
}

struct PreviousSitePath {
    generation: u64,
    steps: Arc<Vec<Step>>,
}

type WireUndo = HashMap<Wire, PreviousSitePath>;

#[pyclass(module = "weaveengine._core")]
pub struct WireMark {
    id: u64,
    undo: Arc<Mutex<WireUndo>>,
}

#[pyclass(module = "weaveengine._core")]
pub struct Topology {
    gates: HashMap<usize, Vec<Wire>>,
    paths: HashMap<Wire, Path>,
    wire_info: HashMap<Wire, (Option<f64>, Option<i64>)>,
    order: BTreeMap<u64, Wire>,
    next: u64,
    #[pyo3(get)]
    load: Py<PyArray1<f64>>,
    #[pyo3(get)]
    count: Py<PyArray1<i32>>,
    #[pyo3(get)]
    corner: Py<PyArray2<i32>>,
    load_storage: Py<PyArray1<f64>>,
    count_storage: Py<PyArray1<i32>>,
    corner_storage: Py<PyArray2<i32>>,
    edge_capacity: usize,
    triangle_capacity: usize,
    edges: usize,
    triangles: usize,
    #[pyo3(get, set)]
    epoch: i64,
    stamp_base: (usize, i64),
    stamps: HashMap<usize, i64>,
    marks: Vec<Weak<Mutex<Undo>>>,
    site_marks: Vec<(u64, Weak<Mutex<WireUndo>>)>,
    next_site_mark: u64,
}

impl Topology {
    fn remember_gate(&mut self, py: Python<'_>, edge: usize) {
        self.marks.retain(|weak| {
            if let Some(mark) = weak.upgrade() {
                mark.lock().unwrap().gates.entry(edge).or_insert_with(|| {
                    let load = self.load.bind(py).readonly();
                    let count = self.count.bind(py).readonly();
                    (
                        self.gates.get(&edge).cloned().unwrap_or_default(),
                        load.as_array()[edge],
                        count.as_array()[edge],
                    )
                });
                true
            } else {
                false
            }
        });
    }

    fn remember_corner(&mut self, py: Python<'_>, tri: usize) {
        self.marks.retain(|weak| {
            if let Some(mark) = weak.upgrade() {
                mark.lock().unwrap().corners.entry(tri).or_insert_with(|| {
                    let corner = self.corner.bind(py).readonly();
                    std::array::from_fn(|k| corner.as_array()[[tri, k]])
                });
                true
            } else {
                false
            }
        });
    }

    fn replace_gate(&mut self, edge: usize, row: Vec<Wire>) {
        if row.is_empty() {
            self.gates.remove(&edge);
        } else {
            self.gates.insert(edge, row);
        }
    }

    fn replace_path(&mut self, wire: Wire, path: Option<Path>) {
        if let Some((position, _)) = self.paths.remove(&wire) {
            self.order.remove(&position);
        }
        if let Some(path) = path {
            self.order.insert(path.0, wire);
            self.paths.insert(wire, path);
        }
    }
}

fn steps_array(py: Python<'_>, steps: &[Step]) -> Py<PyArray2<i32>> {
    let flat = steps
        .iter()
        .flat_map(|&(e, t, k, s)| [e, t, k, s])
        .collect();
    let rows = Array2::from_shape_vec((steps.len(), 4), flat).unwrap();
    numpy::PyArray::from_owned_array(py, rows).unbind()
}

impl Topology {
    fn steps(&self, wire: Wire) -> PyResult<&[Step]> {
        self.paths
            .get(&wire)
            .map(|path| path.1.as_slice())
            .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err(wire))
    }

    fn store_path(&mut self, wire: Wire, steps: Vec<Step>, weight: Option<f64>, net: Option<i64>) {
        if let Some(path) = self.paths.get_mut(&wire) {
            path.1 = Arc::new(steps);
        } else {
            let position = self.next;
            self.next += 1;
            self.replace_path(wire, Some((position, Arc::new(steps))));
        }
        self.wire_info.insert(wire, (weight, net));
    }

    fn edit_sites(&mut self, wires: impl Iterator<Item = Wire>, edits: Vec<site_paths::Edit>) {
        self.site_marks.retain(|(_, mark)| mark.strong_count() > 0);
        // This value is greater than every mark that preceded the edit.
        let generation = self.next_site_mark;
        for wire in wires {
            let (weight, net) = self.wire_info.get(&wire).copied().unwrap_or_default();
            self.remember_wire(wire, weight, net);
            for (_, mark) in &self.site_marks {
                if let Some(mark) = mark.upgrade() {
                    mark.lock()
                        .unwrap()
                        .entry(wire)
                        .or_insert_with(|| PreviousSitePath {
                            generation,
                            steps: Arc::clone(&self.paths[&wire].1),
                        });
                }
            }
        }
        site_paths::apply(&mut self.paths, edits);
    }
}

#[pymethods]
impl Topology {
    #[new]
    fn new(py: Python<'_>, edges: usize, triangles: usize) -> Self {
        let load = PyArray1::from_vec(py, vec![0.; edges]).unbind();
        let count = PyArray1::from_vec(py, vec![0; edges]).unbind();
        let corner = numpy::PyArray::from_owned_array(py, Array2::zeros((triangles, 3))).unbind();
        Self {
            gates: HashMap::new(),
            paths: HashMap::new(),
            wire_info: HashMap::new(),
            order: BTreeMap::new(),
            next: 0,
            load_storage: load.clone_ref(py),
            count_storage: count.clone_ref(py),
            corner_storage: corner.clone_ref(py),
            load,
            count,
            corner,
            edge_capacity: edges,
            triangle_capacity: triangles,
            edges,
            triangles,
            epoch: 0,
            stamp_base: (0, 0),
            stamps: HashMap::new(),
            marks: Vec::new(),
            site_marks: Vec::new(),
            next_site_mark: 0,
        }
    }

    fn mark(&mut self) -> TopologyMark {
        let undo = Arc::new(Mutex::new(Undo::default()));
        self.marks.retain(|weak| weak.strong_count() > 0);
        self.marks.push(Arc::downgrade(&undo));
        TopologyMark {
            undo,
            edges: self.edges,
            triangles: self.triangles,
        }
    }

    fn gate(&self, edge: usize) -> Vec<Wire> {
        self.gates.get(&edge).cloned().unwrap_or_default()
    }

    fn payload_bytes(&self) -> (usize, usize, usize, usize) {
        use std::mem::size_of;
        let gates = self.gates.capacity() * size_of::<(usize, Vec<Wire>)>()
            + self
                .gates
                .values()
                .map(|row| row.capacity() * size_of::<Wire>())
                .sum::<usize>();
        let corners = self.triangle_capacity * size_of::<[i32; 3]>();
        let paths = self.paths.capacity() * size_of::<(Wire, Path)>()
            + self
                .paths
                .values()
                .map(|path| path.1.capacity() * size_of::<Step>())
                .sum::<usize>()
            + self.order.len() * size_of::<(u64, Wire)>();
        let load_and_count = self.edge_capacity * (size_of::<f64>() + size_of::<i32>())
            + self.stamps.capacity() * size_of::<(usize, i64)>();
        (gates, corners, paths, load_and_count)
    }

    fn gate_rows(&self) -> Vec<Vec<Wire>> {
        (0..self.edges).map(|edge| self.gate(edge)).collect()
    }

    fn usage(&self, edge: usize) -> usize {
        self.gates.get(&edge).map_or(0, Vec::len)
    }

    fn set_gate(&mut self, py: Python<'_>, edge: usize, row: Vec<Wire>) {
        self.remember_gate(py, edge);
        self.replace_gate(edge, row);
    }

    fn insert_gate(&mut self, py: Python<'_>, edge: usize, pos: usize, wire: Wire) -> Vec<Wire> {
        self.remember_gate(py, edge);
        let row = self.gates.entry(edge).or_default();
        row.insert(pos, wire);
        self.stamps.insert(edge, self.epoch);
        row.clone()
    }

    fn remove_gate(
        &mut self,
        py: Python<'_>,
        edge: usize,
        wire: Wire,
    ) -> PyResult<(usize, Vec<Wire>)> {
        use pyo3::exceptions::PyValueError;
        let pos = self
            .gates
            .get(&edge)
            .and_then(|row| row.iter().position(|&w| w == wire))
            .ok_or_else(|| PyValueError::new_err("wire is absent from gate"))?;
        self.remember_gate(py, edge);
        let row = self.gates.get_mut(&edge).unwrap();
        row.remove(pos);
        let remaining = row.clone();
        if remaining.is_empty() {
            self.gates.remove(&edge);
        }
        self.stamps.insert(edge, self.epoch);
        Ok((pos, remaining))
    }

    fn remember_load(&mut self, py: Python<'_>, edge: usize) {
        self.remember_gate(py, edge);
    }

    fn set_corner(&mut self, py: Python<'_>, tri: usize, row: [i32; 3]) {
        self.remember_corner(py, tri);
        let mut corner = self.corner.bind(py).readwrite();
        for (k, value) in row.into_iter().enumerate() {
            corner.as_array_mut()[[tri, k]] = value;
        }
    }

    fn bump_corner(&mut self, py: Python<'_>, tri: usize, k: usize, delta: i32) {
        self.remember_corner(py, tri);
        self.corner.bind(py).readwrite().as_array_mut()[[tri, k]] += delta;
    }

    fn keys(&self) -> Vec<Wire> {
        self.order.values().copied().collect()
    }

    // Compatibility interface for callers that still explicitly ask for Python tuples.
    fn path(&self, wire: Wire) -> Option<Vec<Step>> {
        self.paths.get(&wire).map(|path| path.1.as_ref().clone())
    }

    fn path_len(&self, wire: Wire) -> PyResult<usize> {
        Ok(self.steps(wire)?.len())
    }

    fn path_array(&self, py: Python<'_>, wire: Wire) -> PyResult<Py<PyArray2<i32>>> {
        Ok(steps_array(py, self.steps(wire)?))
    }

    fn path_gates(&self, py: Python<'_>, wire: Wire) -> PyResult<Py<PyArray1<i32>>> {
        Ok(PyArray1::from_iter(py, self.steps(wire)?.iter().map(|s| s.0)).unbind())
    }

    fn step(&self, wire: Wire, i: isize) -> PyResult<Step> {
        let steps = self.steps(wire)?;
        let i = if i < 0 { i + steps.len() as isize } else { i };
        steps
            .get(i as usize)
            .copied()
            .ok_or_else(|| pyo3::exceptions::PyIndexError::new_err(i))
    }

    fn find_step(&self, wire: Wire, tri: i32) -> PyResult<Option<usize>> {
        Ok(self.steps(wire)?.iter().position(|s| s.1 == tri))
    }

    fn endpoints(&self, wire: Wire) -> PyResult<(i32, i32)> {
        let steps = self.steps(wire)?;
        match (steps.first(), steps.last()) {
            (Some(start), Some(end)) => Ok((start.0, end.0)),
            _ => Err(pyo3::exceptions::PyIndexError::new_err("path is empty")),
        }
    }

    fn gates_of_wires(&self, py: Python<'_>, wires: Vec<Wire>) -> PyResult<Py<PyArray1<i32>>> {
        let mut gates = Vec::new();
        for wire in wires {
            gates.extend(self.steps(wire)?.iter().map(|s| s.0));
        }
        Ok(PyArray1::from_vec(py, gates).unbind())
    }

    fn path_slots(
        &self,
        py: Python<'_>,
        wire: Wire,
        exclude: Vec<Wire>,
    ) -> PyResult<Py<PyArray2<i32>>> {
        let steps = self.steps(wire)?;
        let mut flat = Vec::with_capacity(steps.len() * 4);
        for &(e, t, k, _) in steps {
            let row = self
                .gates
                .get(&(e as usize))
                .ok_or_else(|| crate::invalid("wire is absent from gate"))?;
            let end = row
                .iter()
                .position(|&w| w == wire)
                .ok_or_else(|| crate::invalid("wire is absent from gate"))?;
            let slot = if exclude.is_empty() {
                end
            } else {
                row[..end].iter().filter(|w| !exclude.contains(w)).count()
            };
            flat.extend([e, t, k, slot as i32]);
        }
        Ok(numpy::PyArray::from_owned_array(
            py,
            Array2::from_shape_vec((steps.len(), 4), flat).unwrap(),
        )
        .unbind())
    }

    fn take_path_array(&mut self, py: Python<'_>, wire: Wire) -> PyResult<Py<PyArray2<i32>>> {
        let (position, steps) = self
            .paths
            .remove(&wire)
            .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err(wire))?;
        self.order.remove(&position);
        self.wire_info.remove(&wire);
        Ok(steps_array(py, &steps))
    }

    fn has_wire(&self, wire: Wire) -> bool {
        self.paths.contains_key(&wire)
    }

    fn len_paths(&self) -> usize {
        self.paths.len()
    }

    fn remember_wire(&mut self, wire: Wire, weight: Option<f64>, net: Option<i64>) {
        self.marks.retain(|weak| {
            if let Some(mark) = weak.upgrade() {
                mark.lock()
                    .unwrap()
                    .wires
                    .entry(wire)
                    .or_insert_with(|| (self.paths.get(&wire).cloned(), weight, net));
                true
            } else {
                false
            }
        });
    }

    #[pyo3(signature=(wire, steps, weight=None, net=None))]
    fn set_path(&mut self, wire: Wire, steps: Vec<Step>, weight: Option<f64>, net: Option<i64>) {
        self.store_path(wire, steps, weight, net);
    }

    #[pyo3(signature=(wire, steps, weight=None, net=None))]
    fn set_path_array(
        &mut self,
        wire: Wire,
        steps: PyReadonlyArray2<'_, i32>,
        weight: Option<f64>,
        net: Option<i64>,
    ) -> PyResult<()> {
        let rows = steps.as_array();
        if rows.ncols() != 4 {
            return Err(crate::invalid("a path needs four columns"));
        }
        self.store_path(
            wire,
            rows.outer_iter()
                .map(|r| (r[0], r[1], r[2], r[3]))
                .collect(),
            weight,
            net,
        );
        Ok(())
    }

    fn del_path(&mut self, wire: Wire) {
        self.replace_path(wire, None);
        self.wire_info.remove(&wire);
    }

    fn dimensions(&self) -> (usize, usize) {
        (self.edges, self.triangles)
    }

    fn resize(&mut self, py: Python<'_>, edges: usize, triangles: usize) -> PyResult<()> {
        if edges != self.edges {
            for edge in edges..self.edges {
                self.remember_gate(py, edge);
                self.gates.remove(&edge);
                self.stamps.remove(&edge);
            }
            self.stamp_base.0 = self.stamp_base.0.min(edges);
            if edges > self.edge_capacity {
                self.edge_capacity = edges.max(self.edge_capacity + self.edge_capacity / 8);
                let mut load = self.load.bind(py).readonly().as_array().to_vec();
                let mut count = self.count.bind(py).readonly().as_array().to_vec();
                load.resize(self.edge_capacity, 0.);
                count.resize(self.edge_capacity, 0);
                self.load_storage = PyArray1::from_vec(py, load).unbind();
                self.count_storage = PyArray1::from_vec(py, count).unbind();
            } else if edges < self.edges {
                let mut load = self.load_storage.bind(py).readwrite();
                let mut count = self.count_storage.bind(py).readwrite();
                load.as_slice_mut()?[edges..self.edges].fill(0.);
                count.as_slice_mut()?[edges..self.edges].fill(0);
            }
            let slice = PySlice::new(py, 0, edges as isize, 1);
            self.load = self
                .load_storage
                .bind(py)
                .get_item(&slice)?
                .downcast_into()?
                .unbind();
            self.count = self
                .count_storage
                .bind(py)
                .get_item(&slice)?
                .downcast_into()?
                .unbind();
            self.edges = edges;
        }
        if triangles != self.triangles {
            for tri in triangles..self.triangles {
                self.remember_corner(py, tri);
            }
            if triangles > self.triangle_capacity {
                self.triangle_capacity =
                    triangles.max(self.triangle_capacity + self.triangle_capacity / 8);
                let mut corner: Vec<_> = self
                    .corner
                    .bind(py)
                    .readonly()
                    .as_array()
                    .iter()
                    .copied()
                    .collect();
                corner.resize(3 * self.triangle_capacity, 0);
                let corner = Array2::from_shape_vec((self.triangle_capacity, 3), corner).unwrap();
                self.corner_storage = numpy::PyArray::from_owned_array(py, corner).unbind();
            } else if triangles < self.triangles {
                let mut corner = self.corner_storage.bind(py).readwrite();
                corner.as_slice_mut()?[3 * triangles..3 * self.triangles].fill(0);
            }
            let slice = PySlice::new(py, 0, triangles as isize, 1);
            self.corner = self
                .corner_storage
                .bind(py)
                .get_item(&slice)?
                .downcast_into()?
                .unbind();
            self.triangles = triangles;
        }
        Ok(())
    }

    fn reset_stamps(&mut self) {
        self.epoch += 1;
        self.stamp_base = (self.edges, self.epoch);
        self.stamps = HashMap::new();
    }

    fn stamp(&self, py: Python<'_>) -> Py<PyArray1<i64>> {
        let mut stamp = vec![0; self.edges];
        stamp[..self.stamp_base.0].fill(self.stamp_base.1);
        for (&edge, &value) in &self.stamps {
            stamp[edge] = value;
        }
        PyArray1::from_vec(py, stamp).unbind()
    }

    fn set_stamps(&mut self, stamps: Vec<i64>) {
        let first = stamps.first().copied().unwrap_or(0);
        let prefix = stamps.iter().take_while(|&&value| value == first).count();
        self.stamp_base = (prefix, first);
        self.stamps = stamps
            .into_iter()
            .enumerate()
            .skip(prefix)
            .filter(|&(_, value)| value != 0)
            .collect();
    }

    fn ordered_paths(&self) -> Vec<(Wire, (u64, Vec<Step>))> {
        self.order
            .values()
            .map(|wire| {
                let (id, steps) = &self.paths[wire];
                (*wire, (*id, steps.as_ref().clone()))
            })
            .collect()
    }

    fn ordered_path_arrays(&self, py: Python<'_>) -> Vec<(Wire, Py<PyArray2<i32>>)> {
        self.order
            .values()
            .map(|&wire| (wire, steps_array(py, &self.paths[&wire].1)))
            .collect()
    }

    fn site_mark(&mut self) -> WireMark {
        let id = self.next_site_mark;
        self.next_site_mark += 1;
        let undo = Arc::new(Mutex::new(WireUndo::new()));
        self.site_marks.retain(|(_, weak)| weak.strong_count() > 0);
        self.site_marks.push((id, Arc::downgrade(&undo)));
        WireMark { id, undo }
    }

    fn has_site_marks(&self) -> bool {
        self.site_marks
            .iter()
            .any(|(_, weak)| weak.strong_count() > 0)
    }

    fn clear_site_marks(&mut self) {
        for (_, mark) in self.site_marks.drain(..) {
            if let Some(mark) = mark.upgrade() {
                mark.lock().unwrap().clear();
            }
        }
    }

    fn undo_site(&mut self, mark: &WireMark) -> Vec<Wire> {
        let previous = std::mem::take(&mut *mark.undo.lock().unwrap());
        self.site_marks.retain(|(id, weak)| {
            let Some(undo) = weak.upgrade() else {
                return false;
            };
            if *id > mark.id {
                undo.lock().unwrap().clear();
                return false;
            }
            if *id < mark.id {
                // An outer mark can have first seen a reused wire ID inside
                // this trial. Discard that entry along with the trial's map.
                let mut saved = undo.lock().unwrap();
                for wire in previous.keys() {
                    if saved
                        .get(wire)
                        .is_some_and(|entry| entry.generation > mark.id)
                    {
                        saved.remove(wire);
                    }
                }
            }
            true
        });
        let mut restored = Vec::new();
        for (wire, saved) in previous {
            if self.paths.contains_key(&wire) {
                let (weight, net) = self.wire_info.get(&wire).copied().unwrap_or_default();
                self.remember_wire(wire, weight, net);
                self.paths.get_mut(&wire).unwrap().1 = saved.steps;
                restored.push(wire);
            }
        }
        restored
    }

    fn carry_paths(
        &mut self,
        tri: i32,
        outer: [i32; 3],
        spokes: [i32; 6],
        big: [i32; 3],
        small: [i32; 3],
        nested: [Vec<Wire>; 3],
    ) -> PyResult<()> {
        let edits = site_paths::carry(&self.paths, tri, outer, spokes, big, small, &nested)
            .ok_or_else(|| crate::invalid("wire does not cut the split triangle"))?;
        self.edit_sites(nested.into_iter().flatten(), edits);
        Ok(())
    }

    fn flip_paths(
        &mut self,
        wires: Vec<Wire>,
        diagonal: i32,
        t1: i32,
        t2: i32,
        rim: [i32; 4],
        row: Vec<Wire>,
    ) -> bool {
        let Some(edits) = site_paths::flip(&self.paths, &wires, diagonal, t1, t2, rim, &row) else {
            return false;
        };
        self.edit_sites(wires.into_iter(), edits);
        true
    }

    fn delete_paths(
        &mut self,
        wires: Vec<Wire>,
        removed: Vec<i32>,
        ring: Vec<(i32, bool)>,
        diagonals: Vec<(usize, usize, i32, bool)>,
        triangles: Vec<(i32, [i32; 3])>,
    ) -> Option<(HashMap<i32, Vec<Wire>>, HashMap<i32, [i32; 3]>)> {
        let (edits, gates, corners) = site_paths::delete(
            &self.paths,
            &self.gates,
            &wires,
            &removed,
            &ring,
            &diagonals,
            &triangles,
        )?;
        self.edit_sites(wires.into_iter(), edits);
        Some((gates, corners))
    }

    fn undo(&mut self, py: Python<'_>, mark: &TopologyMark) -> PyResult<()> {
        let undo = mark.undo.lock().unwrap().clone();
        // Preserve other marks when restoring an earlier or a different branch.
        self.resize(
            py,
            self.edges.max(mark.edges),
            self.triangles.max(mark.triangles),
        )?;
        for (edge, (row, load, count)) in undo.gates {
            if edge < mark.edges {
                self.set_gate(py, edge, row);
                self.load.bind(py).readwrite().as_array_mut()[edge] = load;
                self.count.bind(py).readwrite().as_array_mut()[edge] = count;
            }
        }
        for (tri, row) in undo.corners {
            if tri < mark.triangles {
                self.set_corner(py, tri, row);
            }
        }
        for (wire, (path, weight, net)) in undo.wires {
            if path.is_some() {
                self.wire_info.insert(wire, (weight, net));
            } else {
                self.wire_info.remove(&wire);
            }
            self.replace_path(wire, path);
        }
        self.resize(py, mark.edges, mark.triangles)?;
        self.reset_stamps();
        Ok(())
    }

    fn changed_wires(&self, mark: &TopologyMark) -> Vec<(Wire, bool, Option<f64>, Option<i64>)> {
        mark.undo
            .lock()
            .unwrap()
            .wires
            .iter()
            .map(|(&wire, (path, weight, net))| (wire, path.is_some(), *weight, *net))
            .collect()
    }
}
