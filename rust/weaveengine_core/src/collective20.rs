//! Geometric hints only. Legalization and physical acceptance remain mandatory.
use pyo3::prelude::*;
use std::collections::{BTreeMap, BTreeSet};

type P = (f64, f64);
type Id = i64;
type Key = (Id, usize);
type Route = (Key, Id, usize, Vec<(usize, P)>);
fn diff(a: P, b: P) -> P {
    (a.0 - b.0, a.1 - b.1)
}
fn dot(a: P, b: P) -> f64 {
    a.0 * b.0 + a.1 * b.1
}
fn cross(a: P, b: P) -> f64 {
    a.0 * b.1 - a.1 * b.0
}
fn norm(a: P) -> f64 {
    a.0.hypot(a.1)
}
fn unit(a: P) -> Option<P> {
    let n = norm(a);
    (n > 1e-7).then(|| (a.0 / n, a.1 / n))
}
fn dist(a: P, b: P) -> f64 {
    norm(diff(a, b))
}

// Shared gates define the corridor. Orient both paths along the same
// longitudinal axis, including connections stored in reverse order.
fn coupling(
    a: &Route,
    b: &Route,
    shared: usize,
    pitch: f64,
    index: &BTreeMap<usize, usize>,
) -> (bool, f64) {
    let (p, q) = (&a.3, &b.3);
    let (s, t) = (p[0].1, p[p.len() - 1].1);
    let (mut u, mut v) = (q[0].1, q[q.len() - 1].1);
    let Some(axis) = unit(diff(t, s)) else {
        return (false, 0.);
    };
    if dot(axis, diff(v, u)) < 0. {
        std::mem::swap(&mut u, &mut v)
    }
    let Some(other) = unit(diff(v, u)) else {
        return (false, 0.);
    };
    let x = cross(axis, diff(u, s));
    let y = cross(axis, diff(v, t));
    let inverted = dot(axis, other) > 0.7 && x * y < 0. && x.abs().min(y.abs()) > pitch * 0.25;
    let mut angles = 0.;
    let mut span = 0.;
    // Local axial field, weighted by the shorter step, independent of traversal sign.
    let tangents = |path: &[(usize, P)], i: usize| {
        diff(
            path[(i + 1).min(path.len() - 1)].1,
            path[i.saturating_sub(1)].1,
        )
    };
    for (j, (g, _)) in q.iter().enumerate() {
        if let Some(&i) = index.get(g) {
            let (d, e) = (tangents(p, i), tangents(q, j));
            if let (Some(l), Some(r)) = (unit(d), unit(e)) {
                let w = norm(d).min(norm(e));
                angles += w * cross(l, r).powi(2);
                span += w;
            }
        }
    }
    let angle = if span > 0. { angles / span } else { 0. };
    (
        inverted,
        (if inverted { 0.45 } else { 0. }) + 0.18 * angle * (shared as f64 / 4.).min(1.),
    )
}

#[pyfunction]
pub fn corridor_pairs(routes: Vec<Route>, pitch: f64) -> Vec<(Key, Key, bool, f64)> {
    let mut gates: BTreeMap<(usize, usize), Vec<usize>> = BTreeMap::new();
    let mut out = Vec::new();
    for (i, r) in routes.iter().enumerate() {
        let mut hits = BTreeMap::<usize, usize>::new();
        let index = r.3.iter().enumerate().map(|(j, e)| (e.0, j)).collect();
        for (g, _) in &r.3 {
            let peers = gates.entry((r.2, *g)).or_default();
            for &j in peers.iter() {
                if routes[j].0 .0 != r.0 .0 && routes[j].1 != r.1 {
                    *hits.entry(j).or_default() += 1;
                }
            }
            peers.push(i);
        }
        for (j, n) in hits {
            if n < 2 {
                continue;
            }
            let (inv, val) = coupling(r, &routes[j], n, pitch, &index);
            if val > 1e-7 {
                out.push((routes[j].0, r.0, inv, val));
            }
        }
    }
    out
}

// Incremental Steiner heuristic: a new junction lies on existing exposed
// copper. Minimize the sum of distances to the source and a nearby pending
// terminal, keeping the perpendicular foot and octilinear approaches too.
#[pyfunction]
pub fn trunk_taps(src: P, branches: Vec<Vec<P>>, pending: Vec<P>, pitch: f64) -> Vec<P> {
    let next = pending
        .into_iter()
        .filter(|&p| dist(src, p) > pitch)
        .min_by(|a, b| dist(src, *a).total_cmp(&dist(src, *b)));
    let mut pool = Vec::new();
    for line in branches {
        for seg in line.windows(2) {
            let (a, b) = (seg[0], seg[1]);
            let d = diff(b, a);
            if norm(d) < 1e-8 {
                continue;
            }
            let at = |t: f64| (a.0 + d.0 * t, a.1 + d.1 * t);
            let cost = |t: f64| dist(src, at(t)) + next.map_or(0., |p| 0.5 * dist(p, at(t)));
            let foot = (dot(diff(src, a), d) / dot(d, d)).clamp(0., 1.);
            pool.push((cost(foot), at(foot)));
            if next.is_some() {
                let (mut lo, mut hi) = (0., 1.);
                for _ in 0..16 {
                    let (l, r) = ((2. * lo + hi) / 3., (lo + 2. * hi) / 3.);
                    if cost(l) <= cost(r) {
                        hi = r
                    } else {
                        lo = l
                    }
                }
                let t = (lo + hi) * 0.5;
                pool.push((cost(t), at(t)));
            }
            for ax in [(1., 0.), (0., 1.), (1., 1.), (1., -1.)] {
                let den = cross(d, ax);
                if den.abs() < 1e-8 {
                    continue;
                }
                let t = cross(diff(src, a), ax) / den;
                if (0.0..=1.0).contains(&t) {
                    pool.push((cost(t) - pitch * 0.4, at(t)));
                }
            }
        }
    }
    pool.sort_by(|a, b| {
        a.0.total_cmp(&b.0)
            .then(a.1 .0.total_cmp(&b.1 .0))
            .then(a.1 .1.total_cmp(&b.1 .1))
    });
    let mut out = vec![];
    for (_, p) in pool {
        if dist(src, p) > 1e-7 && out.iter().all(|&q| dist(p, q) > pitch * 0.25) {
            out.push(p)
        }
        if out.len() == 4 {
            break;
        }
    }
    out
}

type Guide = (Id, Id, Id, usize, Vec<P>);
#[pyfunction]
pub fn merge_guides(old: Vec<Guide>, new: Vec<Guide>, pads: BTreeMap<Id, Id>) -> Vec<Guide> {
    let mut seen = BTreeSet::new();
    new.into_iter()
        .chain(old)
        .filter(|(n, a, b, l, p)| {
            a != b
                && pads.get(a) == Some(n)
                && pads.get(b) == Some(n)
                && (2..=64).contains(&p.len())
                && p.iter().all(|q| q.0.is_finite() && q.1.is_finite())
                && seen.insert((*n, *a.min(b), *a.max(b), *l))
        })
        .take(2048)
        .collect()
}
type Job = (Option<Id>, Id, (Id, Id), (Id, Id), String);
#[pyfunction]
pub fn donor_order(jobs: Vec<Job>, guides: Vec<Guide>) -> Vec<(usize, Option<usize>)> {
    let mut index = BTreeMap::new();
    for (i, (net, a, b, _, _)) in guides.iter().enumerate() {
        index.entry((*net, *a.min(b), *a.max(b))).or_insert(i);
    }
    let mut order: Vec<_> = jobs
        .iter()
        .enumerate()
        .map(|(i, (_, net, _, (a, b), lane))| {
            let hit = if lane == "plane" {
                None
            } else {
                index.get(&(*net, *a.min(b), *a.max(b))).copied()
            };
            (i, hit)
        })
        .collect();
    order.sort_by_key(|p| p.1.is_none());
    order
}

// Quadratic displacement with a common gap. Project each coordinate onto
// its feasible interval so no update reverses a pair or spends its clearance.
pub fn lanes(pos: &[f64], gaps: &[f64], gap: f64, mean: f64) -> Vec<f64> {
    let mut out = pos.to_vec();
    if gaps.len() + 1 != pos.len() || gaps.iter().any(|&g| g < gap) {
        return out;
    }
    // Symmetric projected Gauss-Seidel. Include span-dependent displacement
    // inertia and stop when the complete forward/backward sweep converges.
    let stiffness = 3. + (pos.len() as f64 / 4.).min(3.);
    for sweep in 0..48 {
        let old = out.clone();
        for k in 0..pos.len() {
            let i = if sweep%2 == 0 {k} else {pos.len()-1-k};
            let (mut sum, mut weight, mut lo, mut hi) = (pos[i], 1., pos[i] - 0.32, pos[i] + 0.32);
            if i > 0 {
                let spacing = pos[i] - pos[i - 1] - gaps[i - 1];
                sum += stiffness * (out[i - 1] + spacing + mean);
                weight += stiffness;
                lo = lo.max(out[i - 1] + spacing + gap);
            }
            if i + 1 < pos.len() {
                let spacing = pos[i + 1] - pos[i] - gaps[i];
                sum += stiffness * (out[i + 1] - spacing - mean);
                weight += stiffness;
                hi = hi.min(out[i + 1] - spacing - gap);
            }
            if lo <= hi {
                out[i] = (sum / weight).clamp(lo, hi)
            }
        }
        if sweep%2==1 && out.iter().zip(old).all(|(v,u)|(v-u).abs()<1e-6){break}
    }
    out
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn reversed_escape() {
        let a = (
            (1, 0),
            1,
            0,
            vec![(1, (0., 0.)), (2, (2., 0.)), (3, (4., 0.)), (4, (6., 0.))],
        );
        let mut b = (
            (2, 0),
            2,
            0,
            vec![(5, (6., 1.)), (3, (4., 0.)), (2, (2., 0.)), (6, (0., -1.))],
        );
        assert!(corridor_pairs(vec![a.clone(), b.clone()], 0.4)[0].2);
        b.3[0].1 .1 = -1.;
        let pair = corridor_pairs(vec![a.clone(), b.clone()], 0.4);
        assert!(!pair[0].2 && pair[0].3 > 0.);
        b.2 = 1;
        assert!(corridor_pairs(vec![a, b], 0.4).is_empty());
    }
    #[test]
    fn junction() {
        let p = trunk_taps(
            (1., 2.),
            vec![vec![(0., 0.), (5., 0.)]],
            vec![(4., 1.)],
            0.2,
        );
        assert!(p.iter().all(|q| q.1 == 0.));
        assert!(p.iter().any(|q| q.0 > 1.1));
    }
    #[test]
    fn donor() {
        let g = (1, 4, 5, 0, vec![(0., 0.), (1., 1.)]);
        let guides = merge_guides(vec![g.clone()], vec![g], BTreeMap::from([(4, 1), (5, 1)]));
        assert_eq!(guides.len(), 1);
        let job = (None, 1, (4, 5), (5, 4), "signal".to_string());
        assert_eq!(donor_order(vec![job], guides), vec![(0, Some(0))]);
    }
    #[test]
    fn quadratic() {
        let row = lanes(&[0., 0.5, 1.5], &[0.3, 0.8], 0.2, 0.55);
        assert!(row[1] > 0.5 && row[1] - row[0] >= 0.4 && row[2] - row[1] >= 0.4);
    }
}
