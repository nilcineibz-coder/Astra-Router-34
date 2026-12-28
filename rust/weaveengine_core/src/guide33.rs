//! Gentle tie breakers for the topological engine and bounded, full-width
//! escape probes. All quantities except ratios and angles are in millimetres.
use pyo3::prelude::*;
use std::collections::BTreeMap;
use std::f64::consts::FRAC_PI_4;

type Point = (f64, f64);

#[derive(Default)]
struct Shape {
    bends: usize,
    acute: usize,
    off: [usize; 3],
    segments: usize,
    length: f64,
    diagonal_error: f64,
    turning: f64,
}

impl Shape {
    fn accumulate(&mut self, points: &[Point], min_run: f64) -> usize {
        let before = self.bends;
        let mut last: Option<Point> = None;
        let Some(mut origin) = points.first().copied() else {
            return 0;
        };
        for &(x, y) in points.iter().skip(1) {
            let (a, b) = (x - origin.0, y - origin.1);
            let len = a.hypot(b);
            if len <= min_run {
                continue;
            }
            origin = (x, y);
            self.length += len;
            self.segments += 1;
            let angle = b.atan2(a);
            let err = (angle - FRAC_PI_4 * (angle / FRAC_PI_4).round()).abs();
            self.diagonal_error += len * err.sin();
            for (i, d) in [2., 5., 10.].iter().enumerate() {
                self.off[i] += usize::from(err.to_degrees() > *d + 1e-8);
            }
            if let Some((u, v)) = last {
                let change = (a * v - b * u).abs().atan2(a * u + b * v);
                if change.to_degrees() > 2. + 1e-8 {
                    self.bends += 1;
                    self.turning += change / FRAC_PI_4;
                    self.acute += usize::from(change.to_degrees() > 90. + 1e-8);
                }
            }
            last = Some((a, b));
        }
        self.bends - before
    }

    fn extra(&self, pitch: f64) -> f64 {
        0.12 * self.diagonal_error
            + pitch * (0.4 * self.bends as f64 + 0.15 * self.turning + 2. * self.acute as f64)
    }
}

/// Midpoints are proxies, not the final track. Damp small variations of the
/// triangulation; never alter the lower bound used by A* or the DRC.
#[pyfunction]
pub fn guide33(points: Vec<Point>, pitch: f64) -> f64 {
    let mut m = Shape::default();
    m.accumulate(&points, pitch * 0.5);
    0.2 * m.extra(pitch)
}

#[pyfunction]
pub fn quality33(
    lines: Vec<Vec<Point>>,
    pitch: f64,
    copper: f64,
    vias: usize,
    worth: f64,
) -> (f64, BTreeMap<&'static str, f64>) {
    let mut m = Shape::default();
    let mut turns = Vec::new();
    for line in lines {
        let n = m.segments;
        let bends = m.accumulate(&line, 1e-9);
        if m.segments > n {
            turns.push(bends);
        }
    }
    turns.sort_unstable();
    let n = turns.len();
    let pct = 100. / (m.segments.max(1) as f64);
    let score = copper + vias as f64 * worth + m.extra(pitch);
    (
        score,
        BTreeMap::from([
            ("shape_score_mm", score),
            ("vias", vias as f64),
            ("copper_mm", copper),
            ("segments", m.segments as f64),
            ("bends", m.bends as f64),
            ("bends_mean", m.bends as f64 / n.max(1) as f64),
            (
                "bends_p95",
                turns
                    .get((95 * n).div_ceil(100).saturating_sub(1))
                    .copied()
                    .unwrap_or(0) as f64,
            ),
            ("bends_max", turns.last().copied().unwrap_or(0) as f64),
            ("acute", m.acute as f64),
            ("off2_pct", m.off[0] as f64 * pct),
            ("off5_pct", m.off[1] as f64 * pct),
            ("off10_pct", m.off[2] as f64 * pct),
            ("length_mm", m.length),
            ("via_worth_mm", worth),
        ]),
    )
}

/// Extra samples only after regular options fail. Cover a bounded number of
/// concentric rings measured from the pad's support in each direction. The
/// caller still tests the exact distance, allowed pour, keepouts and whole stub.
#[pyfunction]
pub fn escape_rings33(
    centre: Point,
    outline: Vec<Point>,
    reach: f64,
    radius: f64,
    pitch: f64,
    width: f64,
    nominal: f64,
) -> Vec<Point> {
    if outline.is_empty() || !(pitch > 0. && width > 0. && nominal > 0. && reach > 0.) {
        return Vec::new();
    }
    let steps = if width > nominal + 1e-9 { 6 } else { 3 };
    let limit = (reach + pitch * steps as f64).min(6.);
    if limit <= reach {
        return Vec::new();
    }
    let mut samples = Vec::with_capacity(steps * 24);
    for i in 1..=steps {
        for j in 0..24 {
            let angle = (j as f64 + 0.5 * (i % 2) as f64) * std::f64::consts::TAU / 24.;
            let (dy, dx) = angle.sin_cos();
            let border = outline
                .iter()
                .map(|&(x, y)| (x - centre.0) * dx + (y - centre.1) * dy)
                .fold(0., f64::max);
            let d = border + radius + reach + (limit - reach) * i as f64 / steps as f64;
            let p = (centre.0 + d * dx, centre.1 + d * dy);
            // Distance from the centre must never grow beyond the requested
            // ring plus the pad's support. Large pads get no special waiver.
            if (p.0 - centre.0).hypot(p.1 - centre.1) <= 6. + radius + 1e-8 {
                samples.push(p);
            }
        }
    }
    samples
}

// When the inflated map has no terminal edge, try real width on the copper
// directly. No vias, no change of layer, no approximation of clearances.
fn tap_paths(a: Point, b: Point, pitch: f64) -> Vec<Vec<Point>> {
    use crate::manual30::manual_path;
    let length = (b.0 - a.0).hypot(b.1 - a.1);
    if !length.is_finite() || !(pitch > 0. && length > 1e-6) {
        return vec![];
    }
    let mut ranked = Vec::new();
    let mut consider = |line: Vec<Point>| {
        if line.len() < 2 || line.first() != Some(&a) || line.last() != Some(&b) {
            return;
        }
        let mut s = Shape::default();
        s.accumulate(&line, 1e-8);
        if s.acute == 0 && s.length <= 1.6 * length + pitch && s.off[1] == 0 {
            ranked.push((s.length + s.extra(pitch), line));
        }
    };
    for reverse in [false, true] {
        consider(manual_path(a, b, reverse));
    }
    for (dx, dy) in [(1., 0.), (-1., 0.), (0., 1.), (0., -1.)] {
        for step in [0.5, 1., 2.] {
            let mid = (a.0 + dx * pitch * step, a.1 + dy * pitch * step);
            let tail = (b.0 + dx * pitch * step, b.1 + dy * pitch * step);
            for reverse in [false, true] {
                let mut line = manual_path(mid, b, reverse);
                line.insert(0, a);
                consider(line);
                let mut other = manual_path(a, tail, reverse);
                other.push(b);
                consider(other);
            }
        }
    }
    ranked.sort_by(|a, b| a.0.total_cmp(&b.0));
    ranked.dedup_by(|a, b| a.1 == b.1);
    ranked.into_iter().take(12).map(|(_, line)| line).collect()
}

#[pyfunction]
pub fn physical_tap33(
    ends: Vec<(Point, Point)>,
    pitch: f64,
    accept: &Bound<'_, PyAny>,
) -> PyResult<Option<Vec<Point>>> {
    let mut tried = 0;
    for (a, b) in ends.into_iter().take(4) {
        for line in tap_paths(a, b, pitch) {
            if accept.call1((&line,))?.extract::<bool>()? {
                return Ok(Some(line));
            }
            tried += 1;
            if tried >= 32 {
                return Ok(None);
            }
        }
    }
    Ok(None)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn taps_are_bounded_and_end_at_the_requested_contacts() {
        let a = (1., 1.);
        let b = (4., 2.);
        let paths = tap_paths(a, b, 0.4);
        assert!(paths.len() >= 2 && paths.len() <= 12);
        assert!(paths.iter().all(|p| p[0] == a && p.last() == Some(&b)));
        assert!(tap_paths(a, a, 0.4).is_empty());
    }
    #[test]
    fn guide_rejects_nothing_and_breaks_ties() {
        let straight = vec![(0., 0.), (1., 1.), (1., 1.), (2., 2.)];
        assert!(guide33(straight.clone(), 0.4) < 1e-8);
        let kink = vec![(0., 0.), (1., 0.), (0.5, 0.5)];
        assert!(guide33(kink.clone(), 0.4) > 0.);
        let (s, m) = quality33(vec![straight, kink], 0.4, 3., 1, 4.);
        assert!(s > 7.);
        assert_eq!(m["acute"], 1.);
        assert_eq!(m["off5_pct"], 0.);
        assert_eq!(m["bends_p95"], 1.);
        assert_eq!(quality33(vec![], 0.4, 0., 0, 4.).0, 0.);
    }
    #[test]
    fn bounded_samples_prioritise_wide_classes() {
        let sample =
            |w, r| escape_rings33((0., 0.), vec![(0.5, 0.), (-0.5, 0.)], r, 0.325, 0.4, w, 0.2);
        assert_eq!(sample(0.2, 2.).len(), 72);
        let wide = sample(0.5, 2.);
        assert_eq!(wide.len(), 144);
        assert!(wide
            .iter()
            .all(|&(x, y)| x.hypot(y) <= 6.325 && x.hypot(y) >= 2.325));
        assert!(sample(0.3, 6.).is_empty());
    }
}
