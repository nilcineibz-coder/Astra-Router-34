//! Local projected descent on fixed-order ribbons and coordinated 45 degree turns.
//! Endpoints and approaches remain fixed; a proposal only becomes copper via Audit.
use super::*;
fn project(y: &[f64], widths: &[f64], gap: f64, limit: f64) -> Option<Vec<f64>> {
    let n = y.len();
    if n < 2 || widths.len() != n {
        return None;
    }
    let sep: Vec<_> = widths
        .windows(2)
        .map(|w| 0.5 * (w[0] + w[1]) + gap)
        .collect();
    let slack = y[n - 1] - y[0] - sep.iter().sum::<f64>();
    let free = (slack / (n - 1) as f64).max(0.);
    let mut z = y.to_vec();
    // Quadratic spacing error plus displacement regularization.
    for _ in 0..32 {
        let mut grad: Vec<_> = z.iter().zip(y).map(|(a, b)| 0.12 * (a - b)).collect();
        for j in 0..n - 1 {
            let error = z[j + 1] - z[j] - sep[j] - free;
            grad[j] -= error;
            grad[j + 1] += error;
        }
        for i in 0..n {
            z[i] = (z[i] - 0.22 * grad[i]).clamp(y[i] - limit, y[i] + limit)
        }
        for i in 1..n {
            z[i] = z[i].max(z[i - 1] + sep[i - 1]);
        }
        z[n - 1] = z[n - 1].min(y[n - 1] + limit);
        for i in (0..n - 1).rev() {
            z[i] = z[i].min(z[i + 1] - sep[i])
        }
    }
    z.iter()
        .zip(y)
        .all(|(a, b)| (a - b).abs() <= limit + EPS)
        .then_some(z)
}
fn approaches(t: &TraceInput, l: Leg) -> Option<(Point, Point)> {
    let i = l.segment;
    let p = &t.6;
    if i == 0 || i + 2 >= p.len() {
        return None;
    }
    let mut entry = unit(sub(p[i], p[i - 1]));
    let mut exit = unit(sub(p[i + 2], p[i + 1]));
    if dot(sub(l.b, l.a), l.axis) < 0. {
        (entry, exit) = (mul(exit, -1.), mul(entry, -1.))
    }
    let ok = |a| cross(a, l.axis).abs() > 0.3 && octilinear(a);
    (ok(entry) && ok(exit)).then_some((entry, exit))
}
// For two adjacent bends require matching incoming and outgoing headings.
// Derive the offset of the connecting leg from the two flanking lane pitches.
fn bend_target(seed: Leg, l: Leg, ts: &[TraceInput], axis: Point) -> Option<f64> {
    let (a, b) = approaches(&ts[seed.trace], seed)?;
    let (c, d) = approaches(&ts[l.trace], l)?;
    if dot(a, c) < 0.9999 || dot(b, d) < 0.9999 {
        return None;
    }
    let ends = |g: Leg| {
        if dot(sub(g.b, g.a), axis) > 0. {
            (g.a, g.b)
        } else {
            (g.b, g.a)
        }
    };
    let (s, t) = ends(seed);
    let (x, y) = ends(l);
    let da = dot(sub(x, s), normal(a));
    let db = dot(sub(y, t), normal(b));
    if da * db <= 0. || (da - db).abs() > 0.65 {
        return None;
    }
    Some(dot(middle(seed), normal(axis)) + (da + db) * 0.5)
}
pub(super) fn groups(
    ts: &[TraceInput],
    vs: &[Via],
    gap: f64,
    bends: bool,
    test: &Bound<'_, PyAny>,
    ready: &Bound<'_, PyAny>,
) -> PyResult<Vec<Group>> {
    let mut legs: Vec<_> = ts
        .iter()
        .enumerate()
        .filter(|(_, t)| !t.4)
        .flat_map(|(i, t)| trace_legs(i, t))
        .collect();
    legs.sort_by(|a, b| b.span.total_cmp(&a.span));
    let mut used = HashSet::new();
    let mut out = vec![];
    for (ix, &seed) in legs.iter().enumerate() {
        if ix % 16 == 0 && !ready.call0()?.is_truthy()? {
            break;
        }
        if used.contains(&seed.trace) {
            continue;
        }
        let u = nearest_axis(seed.axis);
        if cross(seed.axis, u).abs() > 0.07 {
            continue;
        }
        let n = normal(u);
        let (a, b) = interval(seed, u);
        let center = dot(middle(seed), n);
        let mut row = vec![(seed, center, center)];
        let mut nets = HashSet::from([ts[seed.trace].2]);
        for &l in &legs {
            let t = &ts[l.trace];
            if used.contains(&l.trace)
                || t.1 != ts[seed.trace].1
                || nets.contains(&t.2)
                || cross(l.axis, u).abs() > 0.16
            {
                continue;
            }
            let y = dot(middle(l), n);
            if (y - center).abs() > 3.0 {
                continue;
            }
            let (s, e) = interval(l, u);
            if b.min(e) - a.max(s) < 0.45 * l.span.min(seed.span) {
                continue;
            }
            let target = if bends {
                let Some(h) = bend_target(seed, l, ts, u) else {
                    continue;
                };
                if (h - y).abs() > 0.65 {
                    continue;
                }
                h
            } else {
                y
            };
            nets.insert(t.2);
            row.push((l, y, target));
            if row.len() == 10 {
                break;
            }
        }
        if row.len() < if bends { 2 } else { 3 } {
            continue;
        }
        row.sort_by(|a, b| a.1.total_cmp(&b.1));
        let widths: Vec<_> = row.iter().map(|(l, _, _)| ts[l.trace].3).collect();
        let y: Vec<_> = row.iter().map(|r| r.2).collect();
        let Some(z) = project(&y, &widths, gap + 0.015, 0.45) else {
            continue;
        };
        for fraction in [1., 0.55, 0.25] {
            let mut g = Group::default();
            for (j, &(l, off, _)) in row.iter().enumerate() {
                let t = &ts[l.trace];
                let target = off + fraction * (z[j] - off);
                if (target - off).abs() < 0.003 && octilinear(l.axis) {
                    continue;
                }
                if let Some(p) = fit(t, l, u, target, 1.25) {
                    if p != t.6 && allowed(t, &p) {
                        g.lines.push((l.trace, p))
                    }
                }
            }
            if g.lines.is_empty() {
                continue;
            }
            if probe(&g, ts, vs, test)? {
                used.extend(row.iter().map(|x| x.0.trace));
                out.push(g);
                break;
            }
        }
    }
    Ok(out)
}
// Translate a via and keep its original initial heading by intersecting the
// translated approach with the next segment. Never move a pad or far endpoint.
pub(super) fn elbow(t: &TraceInput, p: &mut Vec<Point>) {
    let len = p.len();
    if len < 4 {
        return;
    }
    let mut q = p.clone();
    for (i, j, k) in [(0, 1, 2), (len - 1, len - 2, len - 3)] {
        if p[i] == t.6[i] {
            continue;
        }
        let u = unit(sub(t.6[j], t.6[i]));
        let v = unit(sub(t.6[k], t.6[j]));
        let den = cross(u, v);
        if den.abs() < 0.2 {
            continue;
        }
        let s = cross(sub(t.6[k], p[i]), v) / den;
        let at = add(p[i], mul(u, s));
        if s > 0.12 && dot(sub(q[k], at), v) > 0.12 && dist(at, t.6[j]) < 1.25 {
            q[j] = at
        }
    }
    if allowed(t, &q) && angles(&q).2 >= angles(p).2 && length(&q) < length(p) + 0.25 {
        *p = q
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn widths_and_projection() {
        let z = project(&[0., 0.45, 1.9], &[0.2, 0.4, 0.2], 0.2, 0.6).unwrap();
        assert!(z[1] - z[0] >= 0.5 - EPS && z[2] - z[1] >= 0.5 - EPS);
        assert!((z[2] + z[0] - 2. * z[1]).abs() < 0.1);
        assert!(project(&[0., 0.1], &[0.4; 2], 0.2, 0.1).is_none());
    }
    fn path(y: f64) -> TraceInput {
        (
            3,
            0,
            5,
            0.2,
            false,
            false,
            vec![(0., y), (2., y), (5., 3. + y), (9., 3. + y)],
            (None, None),
            None,
        )
    }
    #[test]
    fn corners_match_arms() {
        let t = [path(0.), path(0.7)];
        let a = trace_legs(0, &t[0]).nth(1).unwrap();
        let b = trace_legs(1, &t[1]).nth(1).unwrap();
        let target = bend_target(a, b, &t, a.axis).unwrap();
        assert!((target - dot(middle(a), normal(a.axis)) - 0.7).abs() < 1e-6);
        let q = fit(&t[1], b, a.axis, target, 1.).unwrap();
        assert_eq!(q[0], t[1].6[0]);
        assert_eq!(q[3], t[1].6[3]);
    }
    #[test]
    fn moved_hole_restores_heading() {
        let t = path(0.);
        let mut q = t.6.clone();
        q[0] = (0., 0.1);
        elbow(&t, &mut q);
        assert_eq!(q[0], (0., 0.1));
        assert!((q[1].1 - 0.1).abs() < 1e-6);
        assert_eq!(q[3], t.6[3]);
    }
}
