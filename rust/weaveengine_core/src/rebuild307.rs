//! Local, read-only rerouting between two chosen vertices. Rectangles are
//! conservative hints (a diagonal trace, for example, can have a large box).
//! Only the editor's exact copper, contact and board checks may accept a path.
use crate::manual30::manual_path;
use pyo3::prelude::*;
use std::f64::consts::FRAC_1_SQRT_2;

type Pt = (f64, f64);
type Path = Vec<Pt>;
type Box2 = (f64, f64, f64, f64);
const EPS: f64 = 1e-9;
// Bound interactive work independently of how much copper the board has.
const MAX_BOXES: usize = 80;
const SEEDS: usize = 24;

fn delta(a: Pt, b: Pt) -> Pt {
    (b.0 - a.0, b.1 - a.1)
}
fn dot(a: Pt, b: Pt) -> f64 {
    a.0 * b.0 + a.1 * b.1
}
fn distance(a: Pt, b: Pt) -> f64 {
    (a.0 - b.0).hypot(a.1 - b.1)
}
fn finite(p: Pt) -> bool {
    p.0.is_finite() && p.1.is_finite()
}
fn corners((x, y, u, v): Box2) -> [Pt; 4] {
    [(x, y), (u, y), (u, v), (x, v)]
}

/// Segment versus rectangle by clipping its parameter interval.
fn intersects(a: Pt, b: Pt, rect: Box2) -> bool {
    let (mut lo, mut hi) = (0.0_f64, 1.0_f64);
    for (x, y, left, right) in [(a.0, b.0, rect.0, rect.2), (a.1, b.1, rect.1, rect.3)] {
        if (y - x).abs() <= EPS {
            if x < left || x > right {
                return false;
            }
        } else {
            let l = (left - x) / (y - x);
            let r = (right - x) / (y - x);
            lo = lo.max(l.min(r));
            hi = hi.min(l.max(r));
            if lo > hi {
                return false;
            }
        }
    }
    true
}

fn snap(x: f64, grid: f64) -> f64 {
    if grid > 0.0 {
        (x / grid).round() * grid
    } else {
        x
    }
}

/// Different constructions often meet along one straight. Remove only
/// interior collinear points before snapping, never alter the anchors.
fn clean(points: Path, grid: f64) -> Path {
    let mut p = Path::new();
    let end = points.last().copied();
    for q in points {
        if p.last().is_some_and(|&v| distance(v, q) <= EPS) {
            continue;
        }
        if p.len() >= 2 {
            let a = p[p.len() - 2];
            let b = p[p.len() - 1];
            let u = delta(a, b);
            let v = delta(b, q);
            if dot(u, v) > 0.0 && (u.0 * v.1 - u.1 * v.0).abs() <= EPS * distance(a, q) {
                p.pop();
            }
        }
        p.push(q);
    }
    let n = p.len();
    // A rotated frame can reconstruct the last anchor one ulp away.
    if n >= 2 {
        p[n - 1] = end.unwrap();
    }
    if n > 2 {
        for q in &mut p[1..n - 1] {
            *q = (snap(q.0, grid), snap(q.1, grid));
        }
    }
    p
}

struct Window<'a> {
    path: &'a [Pt],
    first: usize,
    last: usize,
    pitch: f64,
    grid: f64,
}

impl Window<'_> {
    /// Length plus bend/short-leg costs in units of one copper pitch.
    /// Include both joins to the stationary tails in the angle check.
    fn cost(&self, path: &[Pt], trial: bool) -> Option<f64> {
        let mut cost = 0.0;
        let mut prev = self
            .first
            .checked_sub(1)
            .map(|i| delta(self.path[i], path[0]));
        let following = self
            .path
            .get(self.last + 1)
            .map(|&v| delta(*path.last().unwrap(), v));
        for v in path.windows(2).map(|w| delta(w[0], w[1])).chain(following) {
            let d = v.0.hypot(v.1);
            if d <= EPS || !d.is_finite() {
                return None;
            }
            if let Some(u) = prev {
                let l = u.0.hypot(u.1);
                if l <= EPS {
                    return None;
                }
                let cos = (dot(u, v) / (d * l)).clamp(-1.0, 1.0);
                // Do not let quantization convert a right turn into a hairpin.
                if trial && cos < -1e-6 {
                    return None;
                }
                if cos < 1.0 - 1e-8 {
                    cost += self.pitch * (0.6 + 1.35 * (1.0 - cos).powi(2));
                }
            }
            prev = Some(v);
        }
        for w in path.windows(2) {
            let v = delta(w[0], w[1]);
            let d = distance(w[0], w[1]);
            let skew = (v.0.abs() - v.1.abs()).abs().min(v.0.abs()).min(v.1.abs());
            if skew > 1.01 * self.grid + EPS {
                if trial {
                    return None;
                }
                cost += self.pitch + 0.12 * d;
            }
            cost += d + 0.01 * self.pitch + (0.5 * self.pitch - d).max(0.0);
        }
        Some(cost)
    }
}

/// Slide a parallel middle run in any of the four octilinear frames.
/// Use both immediate diagonals and straight leads for constrained pad exits.
fn channels(a: Pt, b: Pt, levels: &[Pt], pitch: f64, emit: &mut impl FnMut(Path)) {
    let k = FRAC_1_SQRT_2;
    for mut u in [(1., 0.), (0., 1.), (k, k), (k, -k)] {
        if dot(delta(a, b), u) < 0.0 {
            u = (-u.0, -u.1);
        }
        let n = (-u.1, u.0);
        let span = dot(delta(a, b), u);
        let offset = dot(delta(a, b), n);
        if span + EPS < offset.abs() {
            continue;
        }
        let world = |x: f64, y: f64| (a.0 + x * u.0 + y * n.0, a.1 + x * u.1 + y * n.1);
        let mut axes = vec![0., offset, 0.25 * offset, 0.5 * offset, 0.75 * offset];
        axes.extend(levels.iter().map(|&p| dot(delta(a, p), n)));
        axes.sort_by(f64::total_cmp);
        axes.dedup_by(|l, r| (*l - *r).abs() < EPS);
        for y in axes {
            let left = y.abs();
            let right = span - (offset - y).abs();
            if right + EPS < left {
                continue;
            }
            for stub in [0.0, pitch.min((right - left).max(0.) * 0.25)] {
                emit(vec![
                    a,
                    world(stub, 0.),
                    world(left + stub, y),
                    world(right - stub, y),
                    world(span - stub, offset),
                    b,
                ]);
            }
        }
    }
}

/// The first and last indices are inclusive. The editor passes only the
/// intervals free of other fixed vertices. Neither pins nor widths are edited.
#[pyfunction]
#[pyo3(signature=(points, first, last, width, clearance, obstacles, grid_step=0.0, limit=24))]
pub fn manual_rebuild(
    points: Path,
    first: usize,
    last: usize,
    width: f64,
    clearance: f64,
    obstacles: Vec<Box2>,
    grid_step: f64,
    limit: usize,
) -> Vec<Path> {
    let (first, last) = (first.min(last), first.max(last));
    if limit == 0
        || first == last
        || last >= points.len()
        || points.len() > 16384
        || !width.is_finite()
        || width <= 0.0
        || !clearance.is_finite()
        || clearance < 0.0
        || !grid_step.is_finite()
        || grid_step < 0.0
        || points.iter().any(|&p| !finite(p))
    {
        return vec![];
    }
    let old = &points[first..=last];
    let (a, b) = (points[first], points[last]);
    if distance(a, b) <= EPS {
        return vec![];
    }
    let pitch = width + clearance;
    let win = Window {
        path: &points,
        first,
        last,
        pitch,
        grid: grid_step,
    };
    let Some(baseline) = win.cost(old, false) else {
        return vec![];
    };
    let margin = 0.5 * width + clearance;
    let mut boxes = Vec::new();
    for (x, y, r, t) in obstacles {
        if !finite((x, y)) || !finite((r, t)) || x > r || y > t {
            continue;
        }
        let rect = (x - margin, y - margin, r + margin, t + margin);
        // A long diagonal neighbour's enclosing box can cover an anchor.
        // It cannot then distinguish routes. The exact DRC still checks it.
        if intersects(a, a, rect) || intersects(b, b, rect) {
            continue;
        }
        let centre = ((x + r) * 0.5, (y + t) * 0.5);
        let excess = distance(a, centre) + distance(centre, b);
        if intersects(a, b, rect) || excess <= baseline + distance((x, y), (r, t)) {
            boxes.push((!intersects(a, b, rect), excess, rect));
        }
    }
    boxes.sort_by(|x, y| {
        x.0.cmp(&y.0)
            .then(x.1.total_cmp(&y.1))
            .then_with(|| x.2.partial_cmp(&y.2).unwrap_or(std::cmp::Ordering::Equal))
    });
    boxes.truncate(MAX_BOXES);
    let mut levels = Vec::new();
    // Reserve more than the maximum grid rounding on either coordinate.
    let relief = (2. * grid_step).max(0.01 * pitch);
    for &(_, _, (x, y, r, t)) in boxes.iter().take(SEEDS) {
        levels.extend(corners((x - relief, y - relief, r + relief, t + relief)));
    }
    let stride = old.len().div_ceil(SEEDS);
    levels.extend(old[1..old.len() - 1].iter().step_by(stride).copied());

    let mut ranked = Vec::new();
    let mut emit = |raw| {
        let p = clean(raw, grid_step);
        if p.len() < 2 || p[0] != a || *p.last().unwrap() != b {
            return;
        }
        let Some(score) = win.cost(&p, true) else {
            return;
        };
        if score + EPS >= baseline {
            return;
        }
        let conflicts = boxes
            .iter()
            .filter(|&&(_, _, r)| p.windows(2).any(|w| intersects(w[0], w[1], r)))
            .count();
        ranked.push((conflicts, score, p));
    };
    channels(a, b, &levels, pitch, &mut emit);
    for pivot in levels {
        for left in [false, true] {
            let head = manual_path(a, pivot, left);
            for right in [false, true] {
                let mut p = head.clone();
                p.extend(manual_path(pivot, b, right).into_iter().skip(1));
                emit(p);
            }
        }
    }
    ranked.sort_by(|x, y| {
        x.0.cmp(&y.0)
            .then(x.1.total_cmp(&y.1))
            .then(x.2.len().cmp(&y.2.len()))
            .then_with(|| x.2.partial_cmp(&y.2).unwrap_or(std::cmp::Ordering::Equal))
    });
    let mut result: Vec<Path> = Vec::new();
    for (_, _, p) in ranked {
        if result
            .iter()
            .any(|q| q.len() == p.len() && q.iter().zip(&p).all(|(&u, &v)| distance(u, v) < EPS))
        {
            continue;
        }
        result.push(p);
        if result.len() == limit.min(48) {
            break;
        }
    }
    result
        .into_iter()
        .map(|p| {
            points[..first]
                .iter()
                .chain(&p)
                .chain(&points[last + 1..])
                .copied()
                .collect()
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keeps_both_pins_and_stationary_tails() {
        let path = vec![
            (-3., 0.),
            (0., 0.),
            (0., 2.),
            (10., 2.),
            (10., 0.),
            (13., 0.),
        ];
        let expected = vec![path[0], path[1], path[4], path[5]];
        let result = manual_rebuild(path.clone(), 4, 1, 0.2, 0.2, vec![], 0.001, 24);
        assert_eq!(result[0], expected);
        assert_eq!(
            result,
            manual_rebuild(path, 1, 4, 0.2, 0.2, vec![], 0.001, 24)
        );
        for route in result {
            assert_eq!(&route[..2], &expected[..2]);
            assert_eq!(&route[route.len() - 2..], &expected[2..]);
        }
    }

    #[test]
    fn routes_around_both_sides_first_and_limits_candidates() {
        let path = vec![(0., 0.), (0., 4.), (12., 4.), (12., 0.)];
        let obs = vec![(4., -1., 8., 1.)];
        let result = manual_rebuild(path.clone(), 0, 3, 0.2, 0.2, obs.clone(), 0.001, 24);
        let blocked = |p: &Path| {
            p.windows(2)
                .any(|s| intersects(s[0], s[1], (3.7, -1.3, 8.3, 1.3)))
        };
        assert!(!blocked(&result[0]));
        assert!(result
            .iter()
            .any(|p| !blocked(p) && p.iter().any(|q| q.1 > 1.3)));
        assert!(result
            .iter()
            .any(|p| !blocked(p) && p.iter().any(|q| q.1 < -1.3)));
        for route in &result {
            assert_ne!(route, &path);
            for w in route.windows(2) {
                let (x, y) = delta(w[0], w[1]);
                assert!(x.hypot(y) > EPS);
                assert!(x.abs() < EPS || y.abs() < EPS || (x.abs() - y.abs()).abs() < EPS);
            }
        }
        assert_eq!(
            manual_rebuild(path, 0, 3, 0.2, 0.2, obs, 0.001, 1),
            result[..1]
        );
    }

    #[test]
    fn quantizes_only_the_new_interior_vertices() {
        let p = vec![
            (0.003, 0.004),
            (-1., 0.),
            (-1., 6.),
            (7., 6.),
            (7.003, 3.004),
        ];
        let result = manual_rebuild(p.clone(), 0, 4, 0.2, 0.18, vec![], 0.01, 12);
        assert!(!result.is_empty());
        for q in result {
            assert_eq!(p.first(), q.first());
            assert_eq!(p.last(), q.last());
            assert!(q.len() >= 3);
            for &(x, y) in &q[1..q.len() - 1] {
                assert!((snap(x, 0.01) - x).abs() < EPS && (snap(y, 0.01) - y).abs() < EPS);
            }
        }
    }

    #[test]
    fn no_hairpin_at_boundary_with_unmodified_copper() {
        let p = vec![(4., 0.), (0., 0.), (2., 0.), (5., 0.)];
        let win = Window {
            path: &p,
            first: 1,
            last: 3,
            pitch: 0.4,
            grid: 0.001,
        };
        assert!(win.cost(&[p[1], p[3]], true).is_none());
        assert!(win.cost(&[p[1], (0., 2.), (3., 2.), p[3]], true).is_some());
    }

    #[test]
    fn no_op_when_optimal_or_invalid() {
        let p = vec![(2., 3.), (6., 7.)];
        for (a, b) in [(0, 1), (1, 1), (1, usize::MAX)] {
            assert!(manual_rebuild(p.clone(), a, b, 0.2, 0.2, vec![], 0.001, 24).is_empty());
        }
        let skew = vec![(2., 3.), (6., 3.), (6., 7.)];
        assert!(manual_rebuild(skew.clone(), 0, 2, 0., 0.2, vec![], 0.001, 24).is_empty());
        assert!(manual_rebuild(skew.clone(), 0, 2, 0.2, -0.1, vec![], 0.001, 24).is_empty());
        assert!(manual_rebuild(skew, 0, 2, 0.2, 0.2, vec![], 0.001, 0).is_empty());
    }
}
