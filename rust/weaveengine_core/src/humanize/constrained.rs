//! Local quadratic spacing problem. Outer lanes are anchors. Only the two
//! intersections adjoining a translated straight section are allowed to move.
use super::*;

fn solve(gaps: &[f64], free: &[bool], clearance: f64, radius: f64) -> Vec<f64> {
    let mut x = vec![0.; free.len()];
    // Minimise sum (gap_i + x_{i+1} - x_i - mean)^2 + 0.15 sum x_i^2.
    // Fixed ends make mean constant. Exact coordinate minimisation on the
    // feasible interval imposes order, clearance and a trust region.
    for _ in 0..64 {
        let mut change: f64 = 0.;
        for i in 1..x.len() - 1 {
            if !free[i] {
                continue;
            }
            let l = gaps[i - 1] - x[i - 1];
            let r = gaps[i] + x[i + 1];
            let lo = (clearance - l).max(-radius);
            let hi = (r - clearance).min(radius);
            if lo > hi {
                continue;
            }
            let y = ((r - l) / 2.15).clamp(lo, hi);
            change = change.max((x[i] - y).abs());
            x[i] = y;
        }
        if change < 1e-7 {
            break;
        }
    }
    x
}

fn slide(t: &TraceInput, l: Leg, dx: f64) -> Option<Vec<Point>> {
    let i = l.segment;
    let mut p = t.6.clone();
    if i == 0 || i + 2 >= p.len() || t.4 {
        return None;
    }
    for (j, k) in [(i, i - 1), (i + 1, i + 2)] {
        let u = unit(sub(p[j], p[k]));
        let den = dot(u, normal(l.axis));
        if den.abs() < 0.3 || dist(p[j], p[k]) + dx / den < 0.15 {
            return None;
        }
        p[j] = add(p[j], mul(u, dx / den));
    }
    if dot(sub(p[i + 1], p[i]), unit(sub(l.b, l.a))) < 0.85 * l.span
        || !keeps_pad_entries(t, &t.6, &p)
        || angles(&p).1 > angles(&t.6).1
    {
        return None;
    }
    Some(p)
}

type Bundle = Vec<(usize, Vec<Point>)>;
pub(super) fn run(
    traces: &mut [TraceInput],
    gates: &[Gates],
    quantum: f64,
    clearance: f64,
    arc: bool,
    ready: &Bound<'_, PyAny>,
    preview: &Bound<'_, PyAny>,
    commit: &Bound<'_, PyAny>,
) -> PyResult<(usize, usize)> {
    let mut legs: Vec<_> = traces
        .iter()
        .enumerate()
        .flat_map(|(i, t)| trace_legs(i, t))
        .filter(|l| octilinear(l.axis))
        .collect();
    legs.sort_by(|a, b| b.span.total_cmp(&a.span));
    let mut used = HashSet::<usize>::new();
    let mut bundles: Vec<Bundle> = Vec::new();
    let mut tried = 0;
    for seed in &legs {
        if !ready.call0()?.is_truthy()? {
            break;
        }
        if used.contains(&seed.trace) {
            continue;
        }
        let mut row = vec![(0., *seed)];
        for l in &legs {
            if cross(seed.axis, l.axis).abs() > 1e-7 {
                continue;
            }
            if let Some(delta) = adjacent(*seed, *l, traces) {
                row.push((delta, *l))
            }
        }
        if row.len() < 3 {
            continue;
        }
        row.sort_by(|a, b| a.0.total_cmp(&b.0));
        let mut ids = HashSet::new();
        if row
            .iter()
            .any(|(_, l)| used.contains(&l.trace) || !ids.insert(l.trace))
        {
            continue;
        }
        let gaps: Vec<_> = row
            .windows(2)
            .map(|p| p[1].0 - p[0].0 - (traces[p[0].1.trace].3 + traces[p[1].1.trace].3) * 0.5)
            .collect();
        if gaps.iter().any(|g| *g < clearance - EPS) {
            continue;
        }
        let free: Vec<_> = row
            .iter()
            .map(|(_, l)| slide(&traces[l.trace], *l, 0.).is_some())
            .collect();
        let x = solve(&gaps, &free, clearance, 0.5);
        if x.iter().all(|d| d.abs() < 0.01) {
            continue;
        }
        tried += 1;
        'step: for alpha in [1., 0.5, 0.25, 0.125] {
            let mut edits = vec![];
            let mut extra = 0.;
            for ((_, l), d) in row.iter().zip(&x) {
                let t = &traces[l.trace];
                if (d * alpha).abs() < EPS {
                    continue;
                }
                let Some(p) = slide(t, *l, d * alpha) else {
                    continue 'step;
                };
                let Some(g) = gates.get(t.1) else {
                    continue 'step;
                };
                if g.crossings(&p, quantum) != g.crossings(&t.6, quantum)
                    || !preview.call1((t.0, &p, t.3, false, false))?.is_truthy()?
                {
                    continue 'step;
                }
                extra += length(&p) - length(&t.6);
                edits.push((l.trace, p));
            }
            if extra > EPS || edits.is_empty() {
                continue;
            }
            used.extend(&ids);
            bundles.push(edits);
            break;
        }
    }
    // For a translated segment bounded by two fixed lines, path length is
    // affine until a bend disappears. Try the descending direction with
    // backtracking within the same gate sequence. Leave arcs untouched.
    if !arc {
        for l in &legs {
            if !ready.call0()?.is_truthy()? {
                break;
            }
            let t = &traces[l.trace];
            if used.contains(&l.trace) || t.4 || l.segment == 0 || l.segment + 2 >= t.6.len() {
                continue;
            }
            let Some(g) = gates.get(t.1) else { continue };
            let original = length(&t.6);
            let Some(test) = slide(t, *l, 0.0001) else {
                continue;
            };
            let derivative = (length(&test) - original) / 0.0001;
            if derivative.abs() < 0.02 {
                continue;
            }
            tried += 1;
            let signature = g.crossings(&t.6, quantum);
            for step in [0.5, 0.25, 0.125, 0.0625, 0.03125, 0.015625] {
                let Some(p) = slide(t, *l, -step * derivative.signum()) else {
                    continue;
                };
                if length(&p) + 0.005 >= original
                    || g.crossings(&p, quantum) != signature
                    || !preview.call1((t.0, &p, t.3, false, false))?.is_truthy()?
                {
                    continue;
                }
                bundles.push(vec![(l.trace, p)]);
                used.insert(l.trace);
                break;
            }
        }
    }
    let mut accepted = 0;
    let mut stack = vec![bundles.as_slice()];
    while let Some(batch) = stack.pop() {
        if batch.is_empty() || !ready.call0()?.is_truthy()? {
            break;
        }
        let mut candidate = traces.to_vec();
        let mut edits = vec![];
        for (i, p) in batch.iter().flatten() {
            candidate[*i].6 = p.clone();
            edits.push((traces[*i].0, p.clone()));
        }
        let old = metrics(traces, &[]);
        let new = metrics(&candidate, &[]);
        if new.10.unwrap_or(0.) <= old.10.unwrap_or(0.) + EPS
            && new.11 + EPS >= old.11
            && new.3 + EPS >= old.3
            && new.1 <= old.1 + EPS
            && new.4 <= old.4
            && ready.call0()?.is_truthy()?
            && commit
                .call1((6, &edits, Vec::<ViaEdit>::new(), Vec::<WidthEdit>::new()))?
                .is_truthy()?
        {
            traces.clone_from_slice(&candidate);
            accepted += batch.len();
        } else if batch.len() > 1 {
            let (a, b) = batch.split_at(batch.len() / 2);
            stack.extend([b, a]);
        }
    }
    Ok((tried, accepted))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn coupled() {
        let x = solve(&[0.2, 0.9, 0.2], &[false, true, true, false], 0.2, 0.5);
        assert!(x[1] > 0.2 && x[2] < -0.2 && x[0] == 0. && x[3] == 0.);
        assert!(0.9 + x[2] - x[1] >= 0.2);
    }
    #[test]
    fn tighten_keeps_terminals_and_angles() {
        let t: TraceInput = (
            1,
            0,
            1,
            0.2,
            false,
            false,
            vec![(0., 0.), (1., 1.), (4., 1.), (5., 0.)],
            (None, None),
            None,
        );
        let leg = trace_legs(0, &t).find(|l| l.segment == 1).unwrap();
        let p = slide(&t, leg, -0.25).unwrap();
        assert_eq!((p[0], p[3]), (t.6[0], t.6[3]));
        assert!(length(&p) < length(&t.6));
        assert_eq!(angles(&p).0, angles(&t.6).0);
    }
    #[test]
    fn limits() {
        assert_eq!(
            solve(&[0.2, 1., 0.2], &[false, true, false, false], 0.2, 0.1),
            vec![0., 0.1, 0., 0.]
        );
        assert_eq!(
            solve(&[0.2, 0.2], &[false, true, false], 0.2, 0.5),
            vec![0.; 3]
        );
    }
}
