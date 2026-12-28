//! Read-only probes for the manual editor. GEOS supplies the distances
//! from the proposed centreline to the exact axis, centre or polygon.
use pyo3::prelude::*;
use std::f64::consts::{FRAC_PI_4, PI};

type Pt = (f64, f64);
// obstacle radius, local clearance, keepout (no copper clearance)
type Obstacle = (f64, f64, bool);
const EPS: f64 = 1e-9;

fn gap(clearance: f64, (_, local, keepout): Obstacle) -> f64 {
    if keepout {
        0.
    } else {
        clearance.max(local)
    }
}

/// Offsets for a GEOS buffer with 16 chords per quadrant. Circumscribe
/// every circular cap rather than reporting a sliver inside its clearance.
#[pyfunction]
fn space30_offsets(width: f64, clearance: f64, edge: f64, items: Vec<Obstacle>) -> (f64, Vec<f64>) {
    let scale = 1. / (PI / 64.).cos();
    let radius = width / 2.;
    let offsets = items
        .into_iter()
        .map(|row| (radius + row.0 + gap(clearance, row)) * scale)
        .collect();
    ((edge + radius) * scale, offsets)
}

/// Signed gaps and requirements, with the largest deficit first. Never
/// use the conservative polygon approximation for the actual diagnosis.
#[pyfunction]
fn space30_conflicts(
    width: f64,
    clearance: f64,
    items: Vec<(Obstacle, f64)>,
) -> Vec<(usize, f64, f64)> {
    let mut out = vec![];
    for (i, (row, distance)) in items.into_iter().enumerate() {
        let measured = distance - width / 2. - row.0;
        let required = gap(clearance, row);
        if measured < required - EPS {
            out.push((i, measured, required));
        }
    }
    out.sort_by(|a, b| (b.2 - b.1).total_cmp(&(a.2 - a.1)));
    out
}

/// Probe short octilinear escapes in increasing distance from the actual
/// pad bounds, favouring directions towards the far terminal at each step.
/// These are guesses. Every approach and drill must pass the editor oracle.
#[pyfunction]
fn space30_sites(
    source: Pt,
    target: Pt,
    bounds: (f64, f64, f64, f64),
    radius: f64,
    pitch: f64,
) -> Vec<Pt> {
    let aim = (target.1 - source.1).atan2(target.0 - source.0);
    let mut directions: Vec<_> = (0..8).map(|i| i as f64 * FRAC_PI_4).collect();
    directions.sort_by(|a, b| (b - aim).cos().total_cmp(&(a - aim).cos()));
    let mut points = Vec::with_capacity(40);
    for step in [0.05, 0.5, 1., 2., 4.] {
        for &angle in &directions {
            let (dy, dx) = angle.sin_cos();
            let x = if dx > 0. { bounds.2 } else { bounds.0 };
            let y = if dy > 0. { bounds.3 } else { bounds.1 };
            let edge_x = if dx.abs() < EPS {
                f64::INFINITY
            } else {
                (x - source.0) / dx
            };
            let edge_y = if dy.abs() < EPS {
                f64::INFINITY
            } else {
                (y - source.1) / dy
            };
            let distance = edge_x.min(edge_y).max(0.) + radius + step * pitch;
            points.push((source.0 + dx * distance, source.1 + dy * distance));
        }
    }
    points
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(space30_offsets, m)?)?;
    m.add_function(wrap_pyfunction!(space30_conflicts, m)?)?;
    m.add_function(wrap_pyfunction!(space30_sites, m)?)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keepout_uses_the_physical_radius_and_copper_uses_the_larger_gap() {
        let fixed = (0., 1., true);
        let pad = (0.4, 0.3, false);
        let hits = space30_conflicts(0.2, 0.2, vec![(fixed, 0.1), (pad, 0.7), (pad, 0.8)]);
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].0, 1);
        assert!((hits[0].1 - 0.2).abs() < EPS);
        assert_eq!(hits[0].2, 0.3);
        let (edge, offsets) = space30_offsets(0.2, 0.2, 0.3, vec![fixed, pad]);
        assert!(edge >= 0.4 && offsets[0] >= 0.1 && offsets[1] >= 0.8);
    }

    #[test]
    fn probes_start_outside_the_pad_aimed_at_the_target() {
        let pts = space30_sites((4., 5.), (10., 5.), (3., 4., 5., 6.), 0.3, 0.4);
        assert_eq!(pts.len(), 40);
        assert!(pts[0].0 > 5.3 && pts[0].1 == 5.);
        assert!(pts.into_iter().all(|(x, y)| x.is_finite() && y.is_finite()));
    }
}
