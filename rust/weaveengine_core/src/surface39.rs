//! Short same-layer links on actual pad faces. Proposals only: GEOS, the
//! original electrical witnesses and the controller still have the final say.
use pyo3::prelude::*;
use std::collections::BTreeSet;

type Point = (f64, f64);
// net, electrical group, terminal, centre, permitted layers
type Pad = (i64, i64, i64, Point, Vec<usize>);
const MAX_PAIRS: usize = 64;

/// Sweep one network at a time without storing the all-pairs matrix.
#[pyfunction]
pub fn surface_pairs39(
    mut pads: Vec<Pad>,
    reach: f64,
    check: &Bound<'_, PyAny>,
) -> PyResult<Vec<(i64, i64, usize)>> {
    if !reach.is_finite() || reach <= 0. {
        return Ok(vec![]);
    }
    pads.retain(|p| p.3 .0.is_finite() && p.3 .1.is_finite() && !p.4.is_empty());
    pads.sort_by(|a, b| {
        a.0.cmp(&b.0)
            .then(a.3 .0.total_cmp(&b.3 .0))
            .then(a.2.cmp(&b.2))
    });
    let mut bucket = BTreeSet::new();
    let mut scanned = 0;
    for (i, a) in pads.iter().enumerate() {
        for b in &pads[i + 1..] {
            if a.0 != b.0 || b.3 .0 - a.3 .0 > reach {
                break;
            }
            scanned += 1;
            if scanned % 2048 == 0 {
                check.call0()?;
            }
            if a.1 == b.1 || a.2 == b.2 {
                continue;
            }
            let d = (b.3 .0 - a.3 .0).hypot(b.3 .1 - a.3 .1);
            if d > reach {
                continue;
            }
            for &layer in &a.4 {
                if b.4.contains(&layer) {
                    bucket.insert(((d * 1e6).round() as u64, a.2.min(b.2), a.2.max(b.2), layer));
                    if bucket.len() > MAX_PAIRS {
                        bucket.pop_last();
                    }
                }
            }
        }
    }
    Ok(bucket.into_iter().map(|(_, a, b, l)| (a, b, l)).collect())
}

fn project(p: Point, axis: Point) -> Point {
    (p.0 * axis.0 + p.1 * axis.1, p.1 * axis.0 - p.0 * axis.1)
}

// Cross a polygon along a particular routing axis. The half-open rule
// counts vertices only once. Interior holes are vetoed by the caller.
fn interval(poly: &[Point], y: f64, rightmost: bool) -> Option<(f64, f64)> {
    let mut xs = Vec::new();
    for (&p, &q) in poly.iter().zip(poly.iter().cycle().skip(1)) {
        if (p.1 > y) != (q.1 > y) {
            xs.push(p.0 + (y - p.1) * (q.0 - p.0) / (q.1 - p.1));
        }
    }
    if xs.len() < 2 || xs.len() % 2 != 0 {
        return None;
    }
    xs.sort_by(f64::total_cmp);
    let at = if rightmost { xs.len() - 2 } else { 0 };
    let chord = (xs[at], xs[at + 1]);
    (chord.1 - chord.0 > 1e-5).then_some(chord)
}

fn limits(poly: &[Point]) -> (f64, f64) {
    poly.iter()
        .fold((f64::INFINITY, f64::NEG_INFINITY), |(lo, hi), &(_, y)| {
            (lo.min(y), hi.max(y))
        })
}

/// A wide trace's end cap can foul a neighbour when placed at the pad
/// centre. Land inside the facing edges instead and vary the transverse
/// position. Neither the pad nor the trace width is changed.
#[pyfunction]
pub fn surface_paths39(a: Vec<Point>, b: Vec<Point>, width: f64) -> Vec<Vec<Point>> {
    use std::f64::consts::FRAC_1_SQRT_2 as K;
    if !width.is_finite()
        || width <= 0.
        || a.len() < 3
        || b.len() < 3
        || a.iter()
            .chain(&b)
            .any(|&(x, y)| !x.is_finite() || !y.is_finite())
    {
        return vec![];
    }
    let mut ranked = Vec::new();
    for axis in [(1., 0.), (0., 1.), (K, K), (K, -K)] {
        let pa: Vec<_> = a.iter().map(|&p| project(p, axis)).collect();
        let pb: Vec<_> = b.iter().map(|&p| project(p, axis)).collect();
        let (a0, a1) = limits(&pa);
        let (b0, b1) = limits(&pb);
        let (lo, hi) = (a0.max(b0), a1.min(b1));
        if hi <= lo + 1e-5 {
            continue;
        }
        for t in [0.5_f64, 0.3, 0.7, 0.12, 0.88, 0.04, 0.96] {
            let y = lo + (hi - lo) * t;
            for (left, right, flip) in [(&pa, &pb, false), (&pb, &pa, true)] {
                let (Some(l), Some(r)) = (interval(left, y, true), interval(right, y, false))
                else {
                    continue;
                };
                let gap = r.0 - l.1;
                if gap <= 1e-6 {
                    continue;
                }
                let to_world = |x| project((x, y), (axis.0, -axis.1));
                for (depth, inset) in [0.01_f64, 0.03, 0.002].into_iter().enumerate() {
                    let inset = inset.min(0.25 * (r.1 - r.0)).min(0.25 * (l.1 - l.0));
                    let (x, z) = (to_world(l.1 - inset), to_world(r.0 + inset));
                    // Diversify lateral positions before revisiting the same
                    // approach a few microns deeper into either pad.
                    let score = gap + width * (t - 0.5).abs();
                    ranked.push((depth, score, if flip { vec![z, x] } else { vec![x, z] }));
                }
            }
        }
    }
    ranked.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.total_cmp(&b.1)));
    ranked
        .into_iter()
        .take(24)
        .map(|(_, _, line)| line)
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    fn rectangle(x: f64) -> Vec<Point> {
        vec![
            (x - 0.17, -0.675),
            (x + 0.17, -0.675),
            (x + 0.17, 0.675),
            (x - 0.17, 0.675),
        ]
    }
    #[test]
    fn facing_edges_keep_nominal_width() {
        let lines = surface_paths39(rectangle(0.), rectangle(0.5), 0.508);
        let a = lines[0][0];
        let b = lines[0][1];
        assert!((a.0 - 0.16).abs() < 1e-8 && (b.0 - 0.34).abs() < 1e-8);
        assert_eq!(a.1, b.1);
        assert!(a.0 + 0.5 - 0.17 - 0.254 > 0.21);
        assert!(lines.len() <= 24 && lines.iter().any(|line| line[0].1.abs() > 0.4));
        assert_eq!(lines, surface_paths39(rectangle(0.), rectangle(0.5), 0.508));
    }
    #[test]
    fn reverse_direction_and_empty_shapes() {
        let lines = surface_paths39(rectangle(0.5), rectangle(0.), 0.508);
        assert!(lines[0][0].0 > lines[0][1].0);
        assert!(surface_paths39(vec![], rectangle(0.), 0.508).is_empty());
        assert!(surface_paths39(rectangle(0.), rectangle(0.), 0.508).is_empty());
    }
}
