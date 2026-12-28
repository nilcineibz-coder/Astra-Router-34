//! Reconstruct short windows inside the original gate corridor.
use super::*;

// Coalesce forward collinear legs before checking gates and DRC. A redundant
// vertex can make a continuous parallel interval look like two shorter runs.
pub(crate) fn coalesce(path: Vec<Point>) -> Vec<Point> {
    let mut out = Vec::with_capacity(path.len());
    for q in path {
        if out.len() >= 2 {
            let j = out.len() - 1;
            let u = sub(out[j], out[j - 1]);
            let v = sub(q, out[j]);
            if dot(u, v) > 0. && cross(u, v).abs() <= 1e-12 * norm(u) * norm(v) {
                out.pop();
            }
        }
        out.push(q);
    }
    out
}

pub(crate) fn preserves_headings(old: &[Point], new: &[Point]) -> bool {
    let skew = |p: &[Point]| length(p) - angles(p).2;
    skew(new) <= skew(old) + EPS
}

// Compare physical lengths, so adding a long aligned detour cannot buy a
// better percentage. The guardrails apply before the ordered objectives.
pub(crate) fn better(a: &Metrics, b: &Metrics, limit: f64, va: &[Via], vb: &[Via]) -> bool {
    if a.4 > b.4 || a.8 > limit + EPS {
        return false;
    }
    let errors = |m: &Metrics, v: &[Via]| {
        [
            m.8 * (1. - m.3 / 100.),
            -m.11,
            m.10.unwrap_or(0.),
            row_error(v),
            m.6 as f64,
            m.1,
            m.8,
        ]
    };
    for (x, y) in errors(a, va).into_iter().zip(errors(b, vb)) {
        if (x - y).abs() > EPS {
            return x < y;
        }
    }
    false
}

// Decompose a displacement into two adjacent compass headings. Split
// either leg to vary the location of a trunk without changing its length.
fn routes(a: Point, b: Point, width: f64, mut visit: impl FnMut(Vec<Point>)) {
    let d = sub(b, a);
    if super::super::octilinear(d) {
        if norm(d) > EPS {
            visit(vec![a, b]);
        }
        return;
    }
    let k = d.0.abs().min(d.1.abs());
    let diagonal = (d.0.signum() * k, d.1.signum() * k);
    let straight = sub(d, diagonal);
    for (u, v) in [(straight, diagonal), (diagonal, straight)] {
        if norm(u).min(norm(v)) < 0.45 * width {
            continue;
        }
        visit(vec![a, add(a, u), b]);
        for f in [0.5_f64, 0.25, 0.75, 0.125, 0.875] {
            if norm(u) * f.min(1. - f) < 0.65 * width {
                continue;
            }
            let p = add(a, mul(u, f));
            visit(vec![a, p, add(p, v), b]);
        }
    }
}

fn lane_credit(p: &[Point], lanes: &[Leg]) -> f64 {
    p.windows(2)
        .map(|ab| {
            let v = sub(ab[1], ab[0]);
            let n = norm(v);
            let axis = unit(v);
            let mut best = 0_f64;
            for l in lanes {
                if cross(l.axis, axis).abs() > 0.01 {
                    continue;
                }
                let offset = cross(axis, sub(l.a, ab[0])).abs();
                if offset > 2.5 {
                    continue;
                }
                let (x, y) = (dot(axis, sub(l.a, ab[0])), dot(axis, sub(l.b, ab[0])));
                best = best.max(n.min(x.max(y)) - 0_f64.max(x.min(y)));
            }
            best
        })
        .sum()
}

pub(super) fn rebuild(
    t: &TraceInput,
    legs: &[Leg],
    ready: &Bound<'_, PyAny>,
    preserves: &impl Fn(usize, usize, &[Point]) -> bool,
    i: usize,
    preview: &Bound<'_, PyAny>,
    tries: &mut usize,
    reconstruct: bool,
) -> PyResult<Option<Vec<Point>>> {
    let mut p = t.6.clone();
    let max_turns = angles(&p).0 + if reconstruct { 4 } else { 2 };
    let max_length = length(&p) * 1.085;
    let mut end = p.len() - 1;
    let mut changed = false;
    while end > 0 && ready.call0()?.is_truthy()? {
        let mut choices = vec![];
        let old = angles(&p);
        for start in end.saturating_sub(if reconstruct { 10 } else { 4 })..end {
            let window = &p[start..=end];
            let span = length(window);
            let gain = span - angles(window).2;
            if gain < t.3 * 1.5 {
                continue;
            }
            let (a, b) = (p[start], p[end]);
            routes(a, b, t.3, |part| {
                let mut path = p.clone();
                path.splice(start..=end, part.iter().copied());
                let new = angles(&path);
                if new.1 > old.1
                    || new.0 > max_turns
                    || length(&path) > max_length
                    || !keeps_pad_entries(t, &p, &path)
                {
                    return;
                }
                let extra = new.0.saturating_sub(old.0);
                if gain < (extra as f64) * t.3 * 2. {
                    return;
                }
                let deviation = part
                    .iter()
                    .map(|&q| distance_segment(q, a, b))
                    .fold(0., f64::max);
                let merit = gain
                    + (if reconstruct { 0.66 } else { 0.35 }) * lane_credit(&part, legs)
                    - if reconstruct {
                        0.35 * energy::field(&part, legs, t.3) + 0.65 * t.3 * new.0 as f64
                    } else {
                        0.
                    }
                    - 0.2 * deviation
                    - t.3 * (extra + off_axis_entries(t, &path)) as f64;
                choices.push((merit, start, path));
            });
        }
        choices.sort_by(|a, b| b.0.total_cmp(&a.0));
        let mut next = end - 1;
        for (_, start, path) in choices.into_iter().take(if reconstruct { 48 } else { 36 }) {
            *tries += 1;
            if preserves(i, t.1, &path)
                && preview
                    .call1((t.0, &path, t.3, false, false))?
                    .is_truthy()?
            {
                p = path;
                next = start;
                changed = true;
                break;
            }
        }
        end = next;
    }
    Ok(changed.then_some(p))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn replaces_two_point_skew_in_every_quadrant() {
        for b in [(10., 2.), (-3., 9.), (-2., -6.), (9., -3.)] {
            let mut n = 0;
            routes((0., 0.), b, 0.2, |p| {
                assert!(p
                    .windows(2)
                    .all(|w| super::super::super::octilinear(sub(w[1], w[0]))));
                assert_eq!(p.last(), Some(&b));
                assert!(angles(&p).0 <= 2 && angles(&p).1 == 0);
                n += 1;
            });
            assert!(n >= 4);
        }
    }
    #[test]
    fn uninterrupted_runs_except_on_reversal() {
        assert_eq!(
            coalesce(vec![(0., 1.), (1., 1.), (3., 1.), (2., 1.)]),
            vec![(0., 1.), (3., 1.), (2., 1.)]
        );
    }
    #[test]
    fn no_credit_for_crossing_or_distant_lanes() {
        let leg = Leg {
            trace: 1,
            segment: 0,
            a: (2., 1.),
            b: (7., 1.),
            axis: (1., 0.),
            span: 5.,
        };
        assert_eq!(lane_credit(&[(0., 0.), (10., 0.)], &[leg]), 5.);
        assert_eq!(lane_credit(&[(0., 5.), (10., 5.)], &[leg]), 0.);
        assert_eq!(lane_credit(&[(3., 0.), (3., 5.)], &[leg]), 0.);
    }
}
