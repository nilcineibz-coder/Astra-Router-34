//! Model 08. Static search advice and independent, audited geometry optimization.
use super::*;

// sin^2(4 theta), evaluated without the branch cut of atan2.
fn angular(v: Point) -> f64 {
    let n = dot(v, v);
    if n < EPS * EPS {
        return 0.;
    }
    (4. * v.0 * v.1 * (v.0 * v.0 - v.1 * v.1) / (n * n)).powi(2)
}
fn roughness(p: &[Point]) -> f64 {
    p.windows(2)
        .map(|w| {
            let v = sub(w[1], w[0]);
            norm(v) * angular(v)
        })
        .sum()
}

// Bounded, dimensionless terms, measured against the same starting length
// for every proposal. Direction and alignment use each unit of copper once.
pub(super) fn energy(
    ts: &[TraceInput],
    v: &[Via],
    m: &Metrics,
    reference: f64,
    clearance: f64,
) -> f64 {
    let l = m.8.max(EPS);
    // Count the fraction outside the one-degree tolerance as well as
    // squared deviation. A long shallow diagonal must not look almost free.
    let skew = 0.5 * (1. - m.3 / 100.).max(0.) +
        0.5 * ts.iter().map(|t| roughness(&t.6)).sum::<f64>() / l;
    let gap = m.10.unwrap_or(0.);
    let bends = m.1 + 2. * m.4 as f64 / m.7.max(1) as f64;
    0.20 * skew
        + 0.25 / (1. + m.11 / l)
        + 0.15 * gap / (gap + clearance.max(EPS))
        + 0.15 * bends / (bends + 3.)
        + 0.10 * organizer::row_error(v)
        + 0.10 * m.6 as f64 / m.7.max(1) as f64
        + 0.05 * l / (l + reference.max(EPS))
}

// A tangent is undirected. Reversing a neighbour must leave its vote unchanged.
pub(super) fn field(path: &[Point], near: &[Leg], width: f64) -> f64 {
    let mut charge = 0.;
    for w in path.windows(2) {
        let d = sub(w[1], w[0]);
        let span = norm(d);
        if span < EPS {
            continue;
        }
        let axis = unit(d);
        let mut cost = 0.;
        let mut mass = 0.;
        for leg in near {
            let a = sub(leg.a, w[0]);
            let b = sub(leg.b, w[0]);
            let (x, y) = (dot(axis, a), dot(axis, b));
            let overlap = x.max(y).min(span) - x.min(y).max(0.);
            if overlap <= EPS {
                continue;
            }
            let gap = cross(axis, mul(add(a, b), 0.5)).abs();
            let scale = (6. * width).max(0.5);
            let weight = overlap / (1. + (gap / scale).powi(2));
            mass += weight;
            cost += weight * cross(axis, leg.axis).powi(2);
        }
        charge += cost * span / (mass + span);
    }
    charge
}

// Solve the 1D minimum-variance problem between fixed outside lanes.
// With varying widths, the quadratic minimizer has equal edge-to-edge gaps.
pub(super) fn centers(widths: &[f64], low: f64, high: f64, min: f64) -> Option<Vec<f64>> {
    if widths.len() < 2 {
        return None;
    }
    let occupied = widths.windows(2).map(|p| 0.5 * (p[0] + p[1])).sum::<f64>();
    let gap = (high - low - occupied) / (widths.len() - 1) as f64;
    if gap + EPS < min {
        return None;
    }
    let mut pos = vec![low];
    for w in widths.windows(2) {
        pos.push(pos.last().unwrap() + gap + 0.5 * (w[0] + w[1]));
    }
    Some(pos)
}

// Give first access to the largest concentration of irregular copper.
// Length-normalized geometric disorder per layer. Share effort with clean
// layers too, bounded to a factor of two so severe local defects still win.
pub(super) fn layer_weights(traces:&[TraceInput])->std::collections::BTreeMap<usize,f64>{
    let mut totals=std::collections::BTreeMap::new();
    for t in traces.iter().filter(|t| !t.4){
        let v=totals.entry(t.1).or_insert((0.,0.));
        v.0+=roughness(&t.6)+t.3*(angles(&t.6).0+off_axis_entries(t,&t.6)) as f64;
        v.1+=length(&t.6);
    }
    totals.into_iter().map(|(i,(bad,l))|(i,1.+bad/(bad+l.max(EPS)))).collect()
}

pub(super) fn priority(traces: &[TraceInput], clearance: f64) -> Vec<usize> {
    let pitch = refine::region_pitch(clearance);
    let mut pressure = std::collections::BTreeMap::new();
    let mut cells = Vec::new();
    for t in traces {
        let grid = refine::visited(t.1, &t.6, pitch);
        let cost = (roughness(&t.6) + t.3 * (angles(&t.6).0 + off_axis_entries(t, &t.6)) as f64)
            / grid.len().max(1) as f64;
        for c in &grid {
            *pressure.entry(*c).or_insert(0.) += cost;
        }
        cells.push(grid);
    }
    let mut ids: Vec<_> = (0..traces.len()).collect();
    let weights=layer_weights(traces);
    let rank = |i: usize| weights.get(&traces[i].1).copied().unwrap_or(1.)*cells[i].iter().map(|c| pressure[c]).fold(0., f64::max);
    ids.sort_by(|&a, &b| {
        rank(b)
            .total_cmp(&rank(a))
            .then(traces[a].0.cmp(&traces[b].0))
    });
    ids
}

// In the geometric workspace only, permit a bounded corridor change.
// Preview checks the swept area. Accepted batches still require full DRC,
// unchanged copper partitions and unchanged plane connectivity.
pub(super) fn local(t: &TraceInput, p: &[Point], clearance: f64) -> bool {
    if t.4 || p.len() < 2 || p.iter().any(|q| !q.0.is_finite() || !q.1.is_finite()) {
        return false;
    }
    let old = &t.6;
    let limit = (12. * (clearance + t.3)).max(1.);
    let near = |q: Point, line: &[Point]| {
        line.windows(2)
            .any(|w| distance_segment(q, w[0], w[1]) <= limit)
    };
    length(p) <= 1.10 * length(old) + EPS
        && p.iter().all(|q| near(*q, old))
        && old.iter().all(|q| near(*q, p))
        && p.windows(2)
            .all(|w| !close(w[0], w[1]) && near(mul(add(w[0], w[1]), 0.5), old))
}

// Estimate directions from the gate-midpoint polyline. This term is applied
// only when comparing two paths already found by the original search.
#[pyfunction]
pub(crate) fn geometry_advice(
    paths: Vec<Vec<Point>>,
    holes: Vec<Point>,
    existing: Vec<Point>,
) -> f64 {
    let mut value = 0.;
    for p in paths {
        if p.len() < 2 {
            continue;
        }
        let span = length(&p);
        // Accumulated tangent changes, bounded by the shorter leg at each joint.
        // A reversal costs more than two gentle turns. No hard veto.
        for w in p.windows(3) {
            let a = sub(w[1], w[0]);
            let b = sub(w[2], w[1]);
            let scale = norm(a).min(norm(b));
            if scale > EPS {
                value += 0.04 * scale * (1. - dot(unit(a), unit(b)).clamp(-1., 1.));
            }
        }
        value += 0.012 * roughness(&p) + 0.018 * angular(sub(*p.last().unwrap(), p[0])) * span;
    }
    for (i, &x) in holes.iter().enumerate() {
        let mut best = 1_f64;
        for &y in existing.iter().chain(&holes[..i]) {
            let d = sub(x, y);
            if dot(d, d) < 25. {
                best = best.min(angular(d));
            }
        }
        value += 0.12 * best;
    }
    value
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn angular_and_search() {
        assert_eq!(angular((1., -1.)), 0.);
        assert!((angular((1., (std::f64::consts::PI / 8.).tan())) - 1.).abs() < EPS);
        assert!(geometry_advice(vec![vec![(0., 0.), (8., 2.)]], vec![], vec![]) > 0.);
        assert_eq!(geometry_advice(vec![], vec![(2., 2.)], vec![(1., 1.)]), 0.);
    }
    #[test]
    fn lane_widths() {
        let p = centers(&[0.2, 0.4, 0.6], 0., 2., 0.2).unwrap();
        assert!((p[1] - 0.9).abs() < EPS);
        assert!(centers(&[0.2, 0.4, 0.6], 0., 1., 0.2).is_none());
    }
    #[test]
    fn direction_is_axial() {
        let mut l = Leg {
            trace: 1,
            segment: 0,
            a: (1., 1.),
            b: (4., 1.),
            axis: (1., 0.),
            span: 3.,
        };
        let p = [(0., 0.), (5., 2.)];
        let a = field(&p, &[l], 0.2);
        l.axis = (-1., 0.);
        assert!(a > 0. && (a - field(&p, &[l], 0.2)).abs() < EPS);
        assert_eq!(field(&[(0., 0.), (5., 0.)], &[l], 0.2), 0.);
    }
}
