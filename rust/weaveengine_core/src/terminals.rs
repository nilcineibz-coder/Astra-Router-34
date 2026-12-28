use super::invalid;
use numpy::{IntoPyArray, PyReadonlyArray1, PyReadonlyArray2};
use pyo3::{prelude::*, types::PyDict};
use std::collections::HashMap;

/// Flat incidence per vertex, retaining the reference pad encounter order.
#[pyfunction]
pub fn terminals<'py>(
    py: Python<'py>,
    ends: PyReadonlyArray2<'py, i32>,
    kinds: PyReadonlyArray1<'py, i32>,
    owners: PyReadonlyArray1<'py, i32>,
    vertices: usize,
) -> PyResult<Bound<'py, PyDict>> {
    let (ends, kinds, owners) = (ends.as_array(), kinds.as_slice()?, owners.as_slice()?);
    if ends.nrows() != kinds.len() || kinds.len() != owners.len() || ends.ncols() != 2 {
        return Err(invalid("invalid edge tables"));
    }
    let mut counts = vec![0i32; vertices + 1];
    let mut by_pad = HashMap::<i32, Vec<i32>>::new();
    let mut order = Vec::new();
    for (e, (&k, &pad)) in kinds.iter().zip(owners).enumerate() {
        if k == 2 {
            for &v in ends.row(e) {
                if v < 0 || v as usize >= vertices {
                    return Err(invalid("invalid terminal vertex"));
                }
                counts[v as usize + 1] += 1;
            }
            by_pad
                .entry(pad)
                .or_insert_with(|| {
                    order.push(pad);
                    Vec::new()
                })
                .push(e as i32);
        }
    }
    for i in 1..counts.len() {
        counts[i] += counts[i - 1];
    }
    let mut at = counts.clone();
    let mut items = vec![0i32; counts[vertices] as usize];
    let pads = PyDict::new(py);
    for pad in order {
        let edges = by_pad.remove(&pad).unwrap();
        for &e in &edges {
            for &v in ends.row(e as usize) {
                items[at[v as usize] as usize] = e;
                at[v as usize] += 1;
            }
        }
        pads.set_item(pad, edges.into_pyarray(py))?;
    }
    let out = PyDict::new(py);
    out.set_item("pads", pads)?;
    out.set_item("starts", counts.into_pyarray(py))?;
    out.set_item("items", items.into_pyarray(py))?;
    Ok(out)
}
