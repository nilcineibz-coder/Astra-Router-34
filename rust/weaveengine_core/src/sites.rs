//! Atomic-by-row updates of the working topology between searches.
use super::invalid;
use numpy::{PyReadwriteArray1 as W1, PyReadwriteArray2 as W2};
use pyo3::prelude::*;

type TriangleFields<'a> = (W2<'a, i32>, W2<'a, i32>, W2<'a, i32>, W2<'a, f64>);
#[pyfunction]
pub fn write_triangle(
    mut fields: TriangleFields<'_>,
    index: usize,
    vertices: [i32; 3],
    edges: [i32; 3],
    neighbors: [i32; 3],
    centre: [f64; 2],
) -> PyResult<()> {
    let (v, e, n, c) = (
        fields.0.as_slice_mut()?,
        fields.1.as_slice_mut()?,
        fields.2.as_slice_mut()?,
        fields.3.as_slice_mut()?,
    );
    if index >= v.len() / 3 || index >= e.len() / 3 || index >= n.len() / 3 || index >= c.len() / 2
    {
        return Err(invalid("invalid triangle slot"));
    }
    let at = 3 * index;
    v[at..at + 3].copy_from_slice(&vertices);
    e[at..at + 3].copy_from_slice(&edges);
    n[at..at + 3].copy_from_slice(&neighbors);
    c[2 * index..2 * index + 2].copy_from_slice(&centre);
    Ok(())
}
type EdgeFields<'a> = (
    W2<'a, i32>,
    W2<'a, i32>,
    W1<'a, f64>,
    W2<'a, f64>,
    W1<'a, i32>,
    W1<'a, i32>,
    W1<'a, i32>,
    W1<'a, f64>,
);
#[pyfunction]
pub fn write_edge(
    mut fields: EdgeFields<'_>,
    i: usize,
    ends: [i32; 2],
    adjacent: [i32; 2],
    length: f64,
    mid: [f64; 2],
    kind: i32,
    owner: i32,
    cap: i32,
    width: f64,
) -> PyResult<()> {
    let ev = fields.0.as_slice_mut()?;
    let et = fields.1.as_slice_mut()?;
    let el = fields.2.as_slice_mut()?;
    let em = fields.3.as_slice_mut()?;
    let ek = fields.4.as_slice_mut()?;
    let eo = fields.5.as_slice_mut()?;
    let ec = fields.6.as_slice_mut()?;
    let ew = fields.7.as_slice_mut()?;
    if [
        ev.len() / 2,
        et.len() / 2,
        el.len(),
        em.len() / 2,
        ek.len(),
        eo.len(),
        ec.len(),
        ew.len(),
    ]
    .iter()
    .any(|&n| i >= n)
    {
        return Err(invalid("invalid edge slot"));
    }
    ev[2 * i..2 * i + 2].copy_from_slice(&ends);
    et[2 * i..2 * i + 2].copy_from_slice(&adjacent);
    em[2 * i..2 * i + 2].copy_from_slice(&mid);
    el[i] = length;
    ek[i] = kind;
    eo[i] = owner;
    ec[i] = cap;
    ew[i] = width;
    Ok(())
}
