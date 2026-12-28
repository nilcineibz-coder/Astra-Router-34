use super::{invalid, norm};
use numpy::{IntoPyArray, PyArray1, PyReadonlyArray1, PyReadonlyArray2};
use pyo3::{prelude::*, types::PyDict};
use std::collections::HashMap;

/// Boundary neighbors arrive in Triangle's original vertex numbering.
#[pyfunction]
pub fn neighbors<'py>(
    py: Python<'py>,
    n: usize,
    neighbors: HashMap<usize, (i32, i32)>,
) -> PyResult<Bound<'py, PyArray1<i32>>> {
    let mut pairs = vec![-1; 2 * n];
    for (v, (a, b)) in neighbors {
        if v >= n {
            return Err(invalid("boundary vertex outside map"));
        }
        pairs[v * 2..v * 2 + 2].copy_from_slice(&[a, b]);
    }
    Ok(pairs.into_pyarray(py))
}

#[pyfunction]
pub fn edge_geometry<'py>(
    py: Python<'py>,
    vertices: PyReadonlyArray2<'py, f64>,
    ends: PyReadonlyArray2<'py, i32>,
) -> PyResult<Bound<'py, PyDict>> {
    let (v, e) = (vertices.as_array(), ends.as_array());
    if v.ncols() != 2 || e.ncols() != 2 {
        return Err(invalid("expected xy and edge endpoints"));
    }
    let mut mid = Vec::with_capacity(e.len());
    let mut dx = Vec::with_capacity(e.nrows());
    let mut dy = Vec::with_capacity(e.nrows());
    for pair in e.outer_iter() {
        let (u, w) = (pair[0] as usize, pair[1] as usize);
        if u >= v.nrows() || w >= v.nrows() {
            return Err(invalid("invalid edge endpoints"));
        }
        mid.extend([(v[[u, 0]] + v[[w, 0]]) / 2., (v[[u, 1]] + v[[w, 1]]) / 2.]);
        dx.push(v[[w, 0]] - v[[u, 0]]);
        dy.push(v[[w, 1]] - v[[u, 1]]);
    }
    let out = PyDict::new(py);
    out.set_item("mid", mid.into_pyarray(py))?;
    out.set_item("dx", dx.into_pyarray(py))?;
    out.set_item("dy", dy.into_pyarray(py))?;
    Ok(out)
}

#[pyfunction]
pub fn centres<'py>(
    py: Python<'py>,
    tri: PyReadonlyArray2<'py, i32>,
    x: PyReadonlyArray1<'py, f64>,
    y: PyReadonlyArray1<'py, f64>,
) -> PyResult<Bound<'py, PyArray1<f64>>> {
    let (tri, x, y) = (tri.as_array(), x.as_slice()?, y.as_slice()?);
    if tri.ncols() != 3 || x.len() != y.len() {
        return Err(invalid("invalid triangle coordinates"));
    }
    let mut xy = Vec::with_capacity(2 * tri.nrows());
    for t in tri.outer_iter() {
        let (a, b, c) = (t[0] as usize, t[1] as usize, t[2] as usize);
        if a.max(b).max(c) >= x.len() {
            return Err(invalid("invalid vertex"));
        }
        xy.extend([(x[a] + x[b] + x[c]) / 3., (y[a] + y[b] + y[c]) / 3.]);
    }
    Ok(xy.into_pyarray(py))
}

#[pyfunction]
pub fn radius(
    edges: PyReadonlyArray1<'_, i32>,
    ends: PyReadonlyArray2<'_, i32>,
    x: PyReadonlyArray1<'_, f64>,
    y: PyReadonlyArray1<'_, f64>,
    centre: (f64, f64),
) -> PyResult<f64> {
    let (x, y, ends) = (x.as_slice()?, y.as_slice()?, ends.as_array());
    let mut r: f64 = 0.;
    for &e in edges.as_slice()? {
        if e < 0 || e as usize >= ends.nrows() {
            return Err(invalid("invalid terminal edge"));
        }
        for &v in ends.row(e as usize) {
            let v = v as usize;
            if v >= x.len() || v >= y.len() {
                return Err(invalid("invalid terminal vertex"));
            }
            r = r.max(norm::hypot(x[v] - centre.0, y[v] - centre.1));
        }
    }
    Ok(r)
}
