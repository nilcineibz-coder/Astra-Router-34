//! Model 03. Rasterize convex component envelopes on one copper layer.
//! Exact squared Euclidean distance transforms on that grid, with labels.
//! Temporary grids are discarded once gate samples have been taken.
use super::{ComponentInput, PadInput, Point};
use numpy::{IntoPyArray, PyArray1, PyReadonlyArray1, PyReadonlyArray2};
use pyo3::prelude::*;
use std::collections::BTreeMap;

fn cross(a: Point, b: Point, c: Point) -> f64 {
    (b.0 - a.0) * (c.1 - a.1) - (b.1 - a.1) * (c.0 - a.0)
}
fn hull(mut p: Vec<Point>) -> Vec<Point> {
    p.sort_by(|a, b| a.0.total_cmp(&b.0).then(a.1.total_cmp(&b.1)));
    p.dedup();
    if p.len() < 3 {
        return p;
    }
    let mut h = Vec::new();
    for _ in 0..2 {
        let start = h.len();
        for &v in &p {
            while h.len() >= start + 2 && cross(h[h.len() - 2], h[h.len() - 1], v) <= 0. {
                h.pop();
            }
            h.push(v)
        }
        h.pop();
        p.reverse();
    }
    h
}

const FAR: f32 = 1e20;
// Lower envelope of parabolas. Stable tie breaking by smaller source index.
fn transform(w: usize, h: usize, d: &mut [f32], mut labels: Option<&mut [u32]>) {
    let n = w.max(h);
    let mut input = vec![0.; n];
    let mut tag = vec![0; n];
    let mut stack = vec![0usize; n];
    let mut cuts = vec![0.; n];
    for (lines, size, step, delta) in [(h, w, 1, w), (w, h, w, 1)] {
        for row in 0..lines {
            let start = row * delta;
            let mut len = 0;
            for i in 0..size {
                let idx = start + i * step;
                input[i] = d[idx];
                if input[i] >= FAR {
                    continue;
                }
                if let Some(l) = &labels {
                    tag[i] = l[idx];
                }
                let mut s = f64::NEG_INFINITY;
                while len > 0 {
                    let j = stack[len - 1];
                    s = ((input[i] - input[j]) as f64 / (i - j) as f64 + (i + j) as f64) * 0.5;
                    if s > cuts[len - 1] {
                        break;
                    }
                    len -= 1;
                }
                stack[len] = i;
                cuts[len] = s;
                len += 1;
            }
            if len == 0 {
                continue;
            }
            let mut k = 0;
            for i in 0..size {
                while k + 1 < len && cuts[k + 1] < i as f64 {
                    k += 1
                }
                let j = stack[k];
                let idx = start + i * step;
                d[idx] = input[j] + (i.abs_diff(j) as f32).powi(2);
                if let Some(l) = &mut labels {
                    l[idx] = tag[j];
                }
            }
        }
    }
}
pub(super) struct Field {
    origin: Point,
    step: f64,
    w: usize,
    h: usize,
    value: Vec<f32>,
}
impl Field {
    pub(super) fn build(
        pads: &[PadInput],
        parts: &[ComponentInput],
        reach: f64,
        bounds: (f64, f64, f64, f64),
    ) -> Self {
        let (x, y, maxx, maxy) = bounds;
        let step = 0.125f64.max((maxx - x).max(maxy - y) / 1800.);
        let w = ((maxx - x) / step).ceil() as usize + 3;
        let h = ((maxy - y) / step).ceil() as usize + 3;
        let origin = (x - step, y - step);
        let mut owners = BTreeMap::new();
        for (i, (_, ids)) in parts.iter().enumerate() {
            for id in ids {
                owners.insert(*id, i);
            }
        }
        let mut groups = BTreeMap::<usize, Vec<Point>>::new();
        for (i, (id, _, rings, on)) in pads.iter().enumerate() {
            if *on {
                let owner = owners.get(id).copied().unwrap_or(parts.len() + i);
                groups
                    .entry(owner)
                    .or_default()
                    .extend(rings.iter().flatten().copied());
            }
        }
        let mut labels = vec![0; w * h];
        for (id, points) in groups {
            let ring = hull(points);
            if ring.is_empty() {
                continue;
            }
            let (_, b, _, d) = super::extent(ring.iter().copied());
            let col = |u: f64| (((u - origin.0) / step).round() as usize).min(w - 1);
            let row = |v: f64| (((v - origin.1) / step).round() as usize).min(h - 1);
            for j in row(b)..=row(d) {
                let py = origin.1 + j as f64 * step;
                let mut lo = f64::INFINITY;
                let mut hi = f64::NEG_INFINITY;
                for (&(ax, ay), &(bx, by)) in ring.iter().zip(ring.iter().cycle().skip(1)) {
                    if (ay > py) != (by > py) {
                        let px = ax + (bx - ax) * (py - ay) / (by - ay);
                        lo = lo.min(px);
                        hi = hi.max(px);
                    }
                }
                if lo <= hi {
                    labels[j * w + col(lo)..=j * w + col(hi)].fill(id as u32 + 1);
                }
            }
            for (u, v) in ring {
                labels[row(v) * w + col(u)] = id as u32 + 1;
            }
        }
        let mut d: Vec<_> = labels
            .iter()
            .map(|&k| if k == 0 { FAR } else { 0. })
            .collect();
        transform(w, h, &mut d, Some(&mut labels));
        let mut axis = vec![FAR; w * h];
        for j in 1..h - 1 {
            for i in 1..w - 1 {
                let k = j * w + i;
                if d[k] as f64 * step * step > 1.8 * 1.8
                    && [k - w, k, k + w]
                        .iter()
                        .any(|&r| labels[r - 1..=r + 1].iter().any(|&q| q != labels[k]))
                {
                    axis[k] = 0.;
                }
            }
        }
        drop(labels);
        transform(w, h, &mut axis, None);
        for (x, a) in d.iter_mut().zip(axis) {
            *x = sample(*x as f64 * step * step, a as f64 * step * step, reach) as f32;
        }
        Self {
            origin,
            step,
            w,
            h,
            value: d,
        }
    }
    pub(super) fn preview(&self, target: &Bound<'_, pyo3::types::PyList>) -> PyResult<()> {
        // One indexed pixel per grid sample. Qt uses downward-positive rows.
        let pixels: Vec<u8> = self
            .value
            .chunks_exact(self.w)
            .rev()
            .flat_map(|row| row.iter().map(|v| (v * 255.).round() as u8))
            .collect();
        target.append((
            self.origin.0 - self.step / 2.,
            -self.origin.1 - (self.h as f64 - 0.5) * self.step,
            self.step,
            self.w,
            self.h,
            pyo3::types::PyBytes::new(target.py(), &pixels),
        ))
    }
    pub(super) fn at(&self, p: Point) -> f64 {
        let u = ((p.0 - self.origin.0) / self.step).clamp(0., (self.w - 2) as f64);
        let v = ((p.1 - self.origin.1) / self.step).clamp(0., (self.h - 2) as f64);
        let k = (v as usize) * self.w + u as usize;
        let lerp = |i: usize| {
            self.value[i] as f64 * (1. - u.fract()) + self.value[i + 1] as f64 * u.fract()
        };
        lerp(k) * (1. - v.fract()) + lerp(k + self.w) * v.fract()
    }
}
fn sample(d2: f64, a2: f64, reach: f64) -> f64 {
    if d2 >= reach * reach {
        return 0.;
    }
    (-8. * d2 / (reach * reach)).exp() * (1. - 0.75 * (-a2 / (2. * 0.85 * 0.85)).exp())
}

// Axial (double-angle) mean: opposite traces reinforce, crossings cancel.
fn tensor(dx: f64, dy: f64) -> Point {
    let l2 = dx * dx + dy * dy;
    if l2 < 1e-16 {
        return (0., 0.);
    }
    ((dx * dx - dy * dy) / l2, 2. * dx * dy / l2)
}
fn alignment(flow: Point, normal: Point) -> f64 {
    let strength = flow.0.hypot(flow.1);
    if strength < 1e-8 {
        return 0.;
    }
    (0.5 * (strength - flow.0 * normal.0 - flow.1 * normal.1) / (1. + strength)).clamp(0., 1.)
}
#[pyfunction]
#[allow(clippy::too_many_arguments)]
#[pyo3(signature=(base,vx,vy,edges,kind,mids,paths,fixed,weight=1.0,parallel=0.8))]
pub fn model03_flow<'py>(
    py: Python<'py>,
    base: PyReadonlyArray1<f32>,
    vx: PyReadonlyArray1<f64>,
    vy: PyReadonlyArray1<f64>,
    edges: PyReadonlyArray2<i64>,
    kind: PyReadonlyArray1<i64>,
    mids: PyReadonlyArray2<f64>,
    paths: Vec<Vec<usize>>,
    fixed: Vec<Vec<Point>>,
    weight: f64,
    parallel: f64,
) -> PyResult<Bound<'py, PyArray1<f32>>> {
    let mut out = base.as_slice()?.to_vec();
    // gate_cost applies weight and the terminal exemption to the combined field.
    // Normalize only the directional term so its price is independent of repulsion.
    if weight <= 0. || parallel <= 0. {
        return Ok(out.into_pyarray(py));
    }
    let (x, y) = (vx.as_slice()?, vy.as_slice()?);
    let m = mids.as_array();
    let kinds = kind.as_slice()?;
    let mut bins = std::collections::HashMap::<(i32, i32), Point>::new();
    let cell = |x: f64| (x / 1.5).floor() as i32;
    let mut add = |p: Point, q: Point| {
        let (dx, dy) = (q.0 - p.0, q.1 - p.1);
        let len = dx.hypot(dy);
        let dir = tensor(dx, dy);
        let count = len.ceil().clamp(1., 4096.) as usize;
        for i in 0..count {
            let t = (i as f64 + 0.5) / count as f64;
            let b = bins
                .entry((cell(p.0 + dx * t), cell(p.1 + dy * t)))
                .or_default();
            b.0 += dir.0 * len / count as f64;
            b.1 += dir.1 * len / count as f64;
        }
    };
    for path in paths {
        for pair in path.windows(2) {
            let (a, b) = (pair[0], pair[1]);
            if a < m.nrows() && b < m.nrows() {
                add((m[[a, 0]], m[[a, 1]]), (m[[b, 0]], m[[b, 1]]));
            }
        }
    }
    for polygon in fixed {
        // A long capsule represents a pre-existing track. Ignore near-square copper.
        if polygon.len() < 3 {
            continue;
        }
        let (a, b, c, d) = super::extent(polygon.iter().copied());
        let ctr = ((a + c) / 2., (b + d) / 2.);
        let (mut xx, mut xy, mut yy) = (0., 0., 0.);
        for (u, v) in polygon {
            xx += (u - ctr.0).powi(2);
            yy += (v - ctr.1).powi(2);
            xy += (u - ctr.0) * (v - ctr.1);
        }
        if (xx - yy).hypot(2. * xy) < 0.65 * (xx + yy) {
            continue;
        }
        let angle = 0.5 * (2. * xy).atan2(xx - yy);
        let r = 0.5 * (c - a).hypot(d - b);
        let (dx, dy) = (angle.cos() * r, angle.sin() * r);
        add((ctr.0 - dx, ctr.1 - dy), (ctr.0 + dx, ctr.1 + dy));
    }
    if !bins.is_empty() {
        for (i, e) in edges
            .as_array()
            .outer_iter()
            .enumerate()
            .take(out.len().min(kinds.len()).min(m.nrows()))
        {
            if kinds[i] != 0 {
                continue;
            }
            let (a, b) = (e[0] as usize, e[1] as usize);
            if a >= x.len().min(y.len()) || b >= x.len().min(y.len()) {
                continue;
            }
            let (u, v) = (cell(m[[i, 0]]), cell(m[[i, 1]]));
            let mut flow = (0., 0.);
            for du in -1..=1 {
                for dv in -1..=1 {
                    if let Some(&(s, t)) = bins.get(&(u + du, v + dv)) {
                        let k = 1. / (1. + (du * du + dv * dv) as f64);
                        flow.0 += s * k;
                        flow.1 += t * k;
                    }
                }
            }
            // Normal to the crossed gate approximates the direction of passage.
            let normal = tensor(y[b] - y[a], x[a] - x[b]);
            out[i] += ((parallel / weight) * alignment(flow, normal)) as f32;
        }
    }
    Ok(out.into_pyarray(py))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn axial() {
        let t = tensor(1., 0.);
        assert_eq!(t, tensor(-1., 0.));
        assert_eq!(alignment(t, t), 0.);
        assert!(alignment(t, tensor(0., 1.)) > 0.);
    }
    #[test]
    fn discount() {
        assert!((sample(4., 0., 20.) / sample(4., 500., 20.) - 0.25).abs() < 1e-9);
        assert_eq!(sample(400., 0., 20.), 0.);
    }
    #[test]
    fn edt() {
        let mut d = vec![FAR; 20];
        d[1] = 0.;
        d[19] = 0.;
        let mut tags = vec![0; 20];
        tags[1] = 1;
        tags[19] = 2;
        transform(5, 4, &mut d, Some(&mut tags));
        for j in 0..4i32 {
            for i in 0..5i32 {
                let a = (i - 1).pow(2) + j * j;
                let b = (i - 4).pow(2) + (j - 3).pow(2);
                let k = (j * 5 + i) as usize;
                assert_eq!(d[k], a.min(b) as f32);
                if a != b {
                    assert_eq!(tags[k], if a < b { 1 } else { 2 });
                }
            }
        }
    }
}
