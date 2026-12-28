//! Potential on the local dual graph of traversable gates. Walls are
//! insulating, source and destination contacts have fixed potentials 1 and 0.
//! The output is a soft nonnegative toll, never an opening in a wall.
use pyo3::prelude::*;
use std::collections::{BTreeMap, BTreeSet};
type Pt = (f64, f64);
type Layer = (
    usize,
    Vec<Pt>,
    Vec<[i64; 3]>,
    Vec<i64>,
    Vec<usize>,
    Vec<usize>,
    Vec<i64>,
    f64,
);
type Graph = Vec<Vec<(usize, f64)>>;
type Prices = BTreeMap<usize, BTreeMap<usize, f64>>;
fn dist(a: Pt, b: Pt) -> f64 {
    (a.0 - b.0).hypot(a.1 - b.1)
}
fn link(g: &mut Graph, a: usize, b: usize, w: f64) {
    if a != b && w > 0. && w.is_finite() {
        g[a].push((b, w));
        g[b].push((a, w));
    }
}
fn dot(x: &[f64], y: &[f64]) -> f64 {
    x.iter().zip(y).map(|(a, b)| a * b).sum()
}

// Jacobi-preconditioned conjugate gradients on the free rows only.
// Components not joining both terminals get no price.
fn solve(
    g: &Graph,
    bc: &[i8],
    mut tick: impl FnMut() -> PyResult<()>,
) -> PyResult<Option<(Vec<f64>, Vec<bool>, usize)>> {
    let n = g.len();
    let mut seen = vec![false; n];
    let mut active = vec![false; n];
    for i in 0..n {
        if seen[i] || g[i].is_empty() {
            continue;
        }
        let mut list = vec![i];
        seen[i] = true;
        let mut k = 0;
        let mut ends = 0;
        while k < list.len() {
            let a = list[k];
            k += 1;
            if bc[a] >= 0 {
                ends |= 1 << bc[a];
            }
            for &(b, _) in &g[a] {
                if !seen[b] {
                    seen[b] = true;
                    list.push(b)
                }
            }
        }
        if ends == 3 {
            for a in list {
                active[a] = true
            }
        }
    }
    if !active.iter().any(|&a| a) {
        return Ok(None);
    }
    let free: Vec<_> = (0..n).filter(|&i| active[i] && bc[i] < 0).collect();
    let mut x: Vec<_> = bc
        .iter()
        .map(|&v| if v < 0 { 0.5 } else { v as f64 })
        .collect();
    let mut r = vec![0.; n];
    let mut inv = r.clone();
    let mut p = r.clone();
    let mut ap = r.clone();
    for &i in &free {
        inv[i] = 1. / g[i].iter().map(|t| t.1).sum::<f64>();
        r[i] = g[i].iter().map(|&(j, w)| w * (x[j] - x[i])).sum();
        p[i] = r[i] * inv[i];
    }
    let mut rho = dot(&r, &p);
    let tol = (rho * 1e-12).max(1e-22);
    for step in 0..=768 {
        if rho <= tol {
            return Ok(Some((x, active, step)));
        }
        if step % 16 == 0 {
            tick()?;
        }
        for &i in &free {
            ap[i] = g[i].iter().map(|&(j, w)| w * (p[i] - p[j])).sum();
        }
        let denom = dot(&p, &ap);
        if !denom.is_finite() || denom <= 0. {
            break;
        }
        let alpha = rho / denom;
        let mut next = 0.;
        for &i in &free {
            x[i] += alpha * p[i];
            r[i] -= alpha * ap[i];
            next += r[i] * r[i] * inv[i];
        }
        for &i in &free {
            p[i] = inv[i] * r[i] + next / rho * p[i];
        }
        rho = next;
    }
    Ok(None)
}

fn evaluate(
    layers: Vec<Layer>,
    pitch: f64,
    via_cost: f64,
    mut tick: impl FnMut() -> PyResult<()>,
) -> PyResult<(Prices, usize, usize)> {
    let total: usize = layers.iter().map(|l| l.1.len()).sum();
    let mut g = vec![vec![]; total];
    let mut bc = vec![-1; total];
    let mut bridges: BTreeMap<usize, Vec<usize>> = BTreeMap::new();
    let mut offset = 0;
    let mut lengths = vec![0.; total];
    let h = pitch.max(1e-4);
    for (_, points, tris, kinds, src, dst, sites, factor) in &layers {
        tick()?;
        let n = points.len();
        if kinds.len() != n
            || src.iter().chain(dst).any(|&i| i >= n)
            || tris.iter().flatten().any(|&i| i < 0 || i as usize >= n)
        {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "malformed gate map",
            ));
        }
        for &i in src {
            bc[offset + i] = 1
        }
        for &i in dst {
            bc[offset + i] = 0
        }
        let allowed = |i: usize| kinds[i] == 0 || bc[offset + i] >= 0;
        for t in tris {
            for k in 0..3 {
                let (a, b) = (t[k] as usize, t[(k + 1) % 3] as usize);
                if allowed(a) && allowed(b) {
                    let len = dist(points[a], points[b]).max(0.1 * h);
                    link(&mut g, offset + a, offset + b, 1. / (len * factor.max(1.)));
                    lengths[offset + a] += len;
                    lengths[offset + b] += len;
                }
            }
        }
        for i in offset..offset + n {
            lengths[i] /= g[i].len().max(1) as f64;
        }
        for (s, &t) in sites.iter().enumerate() {
            if let Some(tri) = tris.get(t as usize) {
                if let Some(i) = tri.iter().map(|&v| v as usize).find(|&i| allowed(i)) {
                    bridges.entry(s).or_default().push(offset + i);
                }
            }
        }
        offset += n;
    }
    let mut used = BTreeSet::new();
    for row in bridges.values() {
        for (k, &i) in row.iter().enumerate() {
            for &j in &row[..k] {
                if used.insert((i, j)) {
                    link(&mut g, i, j, 1. / via_cost.max(h))
                }
            }
        }
    }
    let Some((x, active, steps)) = solve(&g, &bc, tick)? else {
        return Ok((Prices::new(), 0, used.len()));
    };
    let mut prices = Prices::new();
    offset = 0;
    for (li, points, _, kinds, _, _, _, _) in layers {
        let mut grad = Vec::new();
        for (j, &kind) in kinds.iter().enumerate() {
            let i = offset + j;
            if kind != 0 || !active[i] || lengths[i] <= 0. {
                continue;
            }
            // A gate price is shared by both directions. Use the strongest
            // downhill derivative along a usable successor, independent of ID.
            let downhill = g[i]
                .iter()
                .map(|&(b, w)| w * (x[i] - x[b]))
                .fold(0., f64::max);
            grad.push((j, downhill));
        }
        let mut scale: Vec<_> = grad.iter().map(|p| p.1).filter(|&v| v > 1e-9).collect();
        if !scale.is_empty() {
            scale.sort_by(f64::total_cmp);
            let s = scale[scale.len() / 2];
            for (j, v) in grad {
                let price = lengths[offset + j] * s / (s + v);
                prices.entry(li).or_default().insert(j, price);
            }
        }
        offset += points.len();
    }
    Ok((prices, steps, used.len()))
}
#[pyfunction]
pub fn harmonic_field(
    layers: Vec<Layer>,
    pitch: f64,
    via_cost: f64,
    check: &Bound<'_, PyAny>,
) -> PyResult<(Prices, usize, usize)> {
    evaluate(layers, pitch, via_cost, || check.call0().map(|_| ()))
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn potential_and_insulated_branch() {
        let mut g = vec![vec![]; 6];
        for i in 0..3 {
            link(&mut g, i, i + 1, 1.)
        }
        link(&mut g, 1, 4, 1.);
        let (v, a, _) = solve(&g, &[1, -1, -1, 0, -1, -1], || Ok(()))
            .unwrap()
            .unwrap();
        assert!((v[1] - 2. / 3.).abs() < 1e-9 && (v[2] - 1. / 3.).abs() < 1e-9);
        assert!((v[4] - v[1]).abs() < 1e-9 && !a[5]);
    }
    #[test]
    fn islands_without_contact_have_no_guidance() {
        let mut g = vec![vec![]; 4];
        link(&mut g, 0, 1, 1.);
        link(&mut g, 2, 3, 1.);
        assert!(solve(&g, &[1, -1, -1, 0], || Ok(())).unwrap().is_none())
    }
}
