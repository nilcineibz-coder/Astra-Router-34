//! Exclusive loans of the mutable NumPy search buffers to one A* invocation.
//! Transition tables and retained predecessor chains remain with their layer.
use pyo3::{
    prelude::*,
    types::{PyTuple, PyType},
};
use std::collections::BTreeMap;

type Idle = (usize, usize, Py<PyAny>); // last layer, capacity in bytes, arrays

#[derive(Default)]
#[pyclass(module = "weaveengine._core")]
pub struct SearchBuffers {
    idle: Option<Idle>,
    active: usize,
    peak_active: usize,
    borrows: usize,
    reuses: usize,
    cross_layer: usize,
    peak_nodes: usize,
    peak_bytes: usize,
    busy_ns: u64,
}

#[pymethods]
impl SearchBuffers {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    fn acquire(&mut self, layer: usize) -> Option<Py<PyAny>> {
        self.active += 1;
        self.peak_active = self.peak_active.max(self.active);
        self.borrows += 1;
        self.idle.take().map(|(last, _, arrays)| {
            self.reuses += 1;
            self.cross_layer += usize::from(last != layer);
            arrays
        })
    }

    fn release(
        &mut self,
        layer: usize,
        bytes: usize,
        nodes_touched: usize,
        duration_ns: u64,
        arrays: Option<Py<PyAny>>,
    ) {
        self.active -= 1;
        self.busy_ns += duration_ns;
        self.peak_nodes = self.peak_nodes.max(nodes_touched);
        self.peak_bytes = self.peak_bytes.max(bytes);
        if let Some(arrays) = arrays {
            self.put_idle((layer, bytes, arrays));
        }
    }

    // Memory pressure may discard or spill the idle buffers. Taking ownership
    // here prevents a simultaneous checkout while Python remaps the storage.
    fn take_idle(&mut self) -> Option<Idle> {
        self.idle.take()
    }

    fn put_idle(&mut self, slot: Idle) {
        if self
            .idle
            .as_ref()
            .map_or(true, |current| slot.1 >= current.1)
        {
            self.idle = Some(slot);
        }
    }

    fn stats(&self) -> BTreeMap<&'static str, u64> {
        BTreeMap::from([
            ("active", self.active as u64),
            ("peak_active", self.peak_active as u64),
            ("borrows", self.borrows as u64),
            ("reuses", self.reuses as u64),
            ("cross_layer_reuses", self.cross_layer as u64),
            ("idle_bytes", self.idle.as_ref().map_or(0, |v| v.1) as u64),
            ("peak_bytes_per_loan", self.peak_bytes as u64),
            ("peak_touched_nodes", self.peak_nodes as u64),
            ("total_loan_ns", self.busy_ns),
        ])
    }

    // A parked or copied variant starts with its own empty cache.
    fn __reduce__(&self, py: Python<'_>) -> (Py<PyType>, Py<PyTuple>) {
        (py.get_type::<Self>().unbind(), PyTuple::empty(py).unbind())
    }
}
