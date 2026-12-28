use super::invalid;
use numpy::{IntoPyArray, PyArray1, PyReadonlyArray1, PyReadonlyArray2};
use pyo3::prelude::*;
use std::sync::Arc;

struct Cells {
    starts: Vec<u32>,
    items: Vec<i32>,
    x: f64,
    y: f64,
    cell: f64,
    nx: usize,
    ny: usize,
}

/// Immutable lookup snapshot. Moving a via replaces the grid after invalidation.
#[pyclass(frozen)]
pub struct Grid {
    cells: Arc<Cells>,
}
#[pymethods]
impl Grid {
    #[new]
    fn new(
        triangles: PyReadonlyArray2<'_, i32>,
        vx: PyReadonlyArray1<'_, f64>,
        vy: PyReadonlyArray1<'_, f64>,
        spec: (f64, f64, f64, usize, usize),
    ) -> PyResult<Self> {
        let (x, y, cell, nx, ny) = spec;
        let (vx, vy) = (vx.as_slice()?, vy.as_slice()?);
        let tr = triangles.as_array();
        if nx == 0
            || ny == 0
            || !(cell > 0.)
            || tr.ncols() != 3
            || tr.nrows() > i32::MAX as usize
            || vx.len() != vy.len()
            || tr.iter().any(|&v| v < 0 || v as usize >= vx.len())
        {
            return Err(invalid("invalid triangle grid"));
        }
        let size = nx
            .checked_mul(ny)
            .and_then(|n| n.checked_add(1))
            .ok_or_else(|| invalid("grid too large"))?;
        let mut starts = vec![0u32; size];
        let visit = |put: &mut dyn FnMut(usize, i32)| {
            for (t, tri) in tr.outer_iter().enumerate() {
                let idx = |q: &[f64], origin: f64, k: usize| {
                    ((q[tri[k] as usize] - origin) / cell).floor() as i64
                };
                let xs = [idx(vx, x, 0), idx(vx, x, 1), idx(vx, x, 2)];
                let ys = [idx(vy, y, 0), idx(vy, y, 1), idx(vy, y, 2)];
                for i in (*xs.iter().min().unwrap()).max(0)
                    ..=(*xs.iter().max().unwrap()).min(nx as i64 - 1)
                {
                    for j in (*ys.iter().min().unwrap()).max(0)
                        ..=(*ys.iter().max().unwrap()).min(ny as i64 - 1)
                    {
                        put(i as usize * ny + j as usize, t as i32);
                    }
                }
            }
        };
        visit(&mut |i, _| starts[i + 1] += 1);
        for i in 1..size {
            starts[i] = starts[i]
                .checked_add(starts[i - 1])
                .ok_or_else(|| invalid("grid incidence exceeds u32"))?;
        }
        let mut items = vec![0; starts[size - 1] as usize];
        let mut offsets = starts.clone();
        visit(&mut |i, t| {
            items[offsets[i] as usize] = t;
            offsets[i] += 1;
        });
        Ok(Self {
            cells: Arc::new(Cells {
                starts,
                items,
                x,
                y,
                cell,
                nx,
                ny,
            }),
        })
    }
    fn locate<'py>(
        &self,
        py: Python<'py>,
        tris: PyReadonlyArray2<'py, i32>,
        vx: PyReadonlyArray1<'py, f64>,
        vy: PyReadonlyArray1<'py, f64>,
        points: PyReadonlyArray2<'py, f64>,
    ) -> PyResult<Bound<'py, PyArray1<i64>>> {
        let grid = &self.cells;
        let (vx, vy, tr, pts) = (
            vx.as_slice()?,
            vy.as_slice()?,
            tris.as_array(),
            points.as_array(),
        );
        if pts.ncols() != 2 {
            return Err(invalid("expected xy points"));
        }
        let mut result = Vec::with_capacity(pts.nrows());
        for p in pts.outer_iter() {
            let (x, y) = (p[0], p[1]);
            let i = ((x - grid.x) / grid.cell).floor() as i64;
            let j = ((y - grid.y) / grid.cell).floor() as i64;
            let mut found = -1;
            if i >= 0 && j >= 0 && i < grid.nx as i64 && j < grid.ny as i64 {
                let at = i as usize * grid.ny + j as usize;
                for &t in &grid.items[grid.starts[at] as usize..grid.starts[at + 1] as usize] {
                    let inside = (0..3).all(|k| {
                        let a = tr[[t as usize, (k + 1) % 3]] as usize;
                        let b = tr[[t as usize, (k + 2) % 3]] as usize;
                        (vx[b] - vx[a]) * (y - vy[a]) - (vy[b] - vy[a]) * (x - vx[a]) >= -1e-12
                    });
                    if inside {
                        found = i64::from(t);
                        break;
                    }
                }
            }
            result.push(found);
        }
        Ok(result.into_pyarray(py))
    }
}
