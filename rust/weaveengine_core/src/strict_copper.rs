//! Repair of legacy native boards that used the old one-micron DRC allowance.
//! Only suggest very small changes. The caller checks contacts, full copper
//! clearance, fabrication rules and the final exported geometry separately.
use pyo3::prelude::*;
type Pt = (f64, f64);

fn norm(v: Pt) -> f64 {
    v.0.hypot(v.1)
}
fn diff(a: Pt, b: Pt) -> Pt {
    (a.0 - b.0, a.1 - b.1)
}
fn shift(p: Pt, v: Pt, m: f64) -> Pt {
    (p.0 + v.0 * m, p.1 + v.1 * m)
}
fn dot(a: Pt, b: Pt) -> f64 {
    a.0 * b.0 + a.1 * b.1
}

#[pyfunction]
pub fn copper_offsets(path: Vec<Pt>, at: Pt, away_from: Pt, deficit: f64) -> Vec<Vec<Pt>> {
    let mut out = Vec::new();
    if path.len() < 3
        || path.len() > 1024
        || !(0.0..=0.002).contains(&deficit)
        || path
            .iter()
            .chain([&at, &away_from])
            .any(|p| !p.0.is_finite() || !p.1.is_finite())
    {
        return out;
    }
    let v = diff(at, away_from);
    let magnitude = norm(v);
    if magnitude < 1e-10 {
        return out;
    }
    let axis = (v.0 / magnitude, v.1 / magnitude);
    let closest = path
        .windows(2)
        .enumerate()
        .map(|(i, w)| {
            let dir = diff(w[1], w[0]);
            let t = (dot(diff(at, w[0]), dir) / dot(dir, dir).max(1e-24)).clamp(0., 1.);
            (i, norm(diff(shift(w[0], dir, t), at)))
        })
        .min_by(|a, b| a.1.total_cmp(&b.1))
        .unwrap();
    let (i, distance) = closest;
    if distance > 0.002 {
        return out;
    }
    let last = path.len() - 2;
    let first = i.max(1).min(last);
    let end = (i + 1).min(last);
    let mut spans = vec![(first, end)];
    for n in [1, 2, 4, 8] {
        let range = (first.saturating_sub(n).max(1), (end + n).min(last));
        if !spans.contains(&range) {
            spans.push(range);
        }
    }
    if first != end {
        spans.extend([(first, first), (end, end)]);
    }
    // Try the smallest movement first and preserve the endpoints exactly.
    for margin in [0.0005, 0.0015, 0.003, 0.006, 0.010, 0.016, 0.025, 0.04] {
        for &(lo, hi) in &spans {
            let mut moved = path.clone();
            for p in &mut moved[lo..=hi] {
                *p = shift(*p, axis, deficit + margin);
            }
            // No reversed or collapsed segment, even at a short shoulder.
            if path
                .windows(2)
                .zip(moved.windows(2))
                .all(|(u, v)| dot(diff(u[1], u[0]), diff(v[1], v[0])) > 1e-12)
            {
                out.push(moved);
            }
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn only_moves_interior_away_from_conflict() {
        let path = vec![(0., 0.), (1., 0.), (2., 0.), (3., 0.)];
        let moves = copper_offsets(path.clone(), (1.1, 0.), (1.1, 1.), 0.0007);
        assert!(!moves.is_empty());
        for m in moves {
            assert_eq!(m[0], path[0]);
            assert_eq!(m[3], path[3]);
            assert!(m[1].1 <= 0. && m[2].1 <= 0.);
        }
    }
    #[test]
    fn no_arbitrary_reroute() {
        let path = vec![(0., 0.), (1., 0.), (2., 0.)];
        for (at, from, gap) in [
            ((1., 0.), (1., 0.), 0.001),
            ((9., 1.), (5., 0.), 0.001),
            ((1., 0.), (1., 1.), 0.01),
        ] {
            assert!(copper_offsets(path.clone(), at, from, gap).is_empty())
        }
    }
}
