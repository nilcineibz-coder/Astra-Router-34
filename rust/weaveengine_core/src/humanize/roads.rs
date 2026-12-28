//! Model 09. Sample the distance transform across each free passage.
//! A ridge balances the nearest walls on the two sides. Only the geometric
//! audit may authorize a move. The field itself has no electrical authority.
use super::*;
type Rect = [f64; 4];
type Settings = (f64, f64, f64, f64); // reach, fanout, repulsion, parallelism

fn nearby(t: &TraceInput, fixed: &[FixedCopper], vias: &[Via], reach: f64) -> Vec<Rect> {
    let mut x = f64::INFINITY;
    let mut y = x;
    let mut u = -x;
    let mut v = -x;
    for &(a, b) in &t.6 {
        x = x.min(a);
        u = u.max(a);
        y = y.min(b);
        v = v.max(b);
    }
    let margin = 2. * reach;
    let near = |r: &Rect| {
        r[0] <= u + margin && r[2] >= x - margin && r[1] <= v + margin && r[3] >= y - margin
    };
    fixed
        .iter()
        .filter(|(layers, r)| near(r) && layers.contains(&t.1))
        .map(|(_, r)| *r)
        .chain(
            vias.iter()
                .map(|h| {
                    let (a, b) = h.2;
                    [a - h.3, b - h.3, a + h.3, b + h.3]
                })
                .filter(near),
        )
        .collect()
}

// Nearest opposing boundaries, measured from copper edge. Fixed polygons
// use conservative envelope proxies for ranking; final checks use real shapes.
fn sides(q: Point, n: Point, rects: &[Rect], reach: f64, width: f64) -> (f64, f64) {
    let mut l = reach * reach;
    let mut r = l;
    for &[x, y, u, v] in rects {
        let a = q.0.clamp(x, u) - q.0;
        let b = q.1.clamp(y, v) - q.1;
        let d = a * a + b * b;
        if d >= l.max(r) {
            continue;
        }
        let side = dot((a, b), n);
        if side >= -EPS {
            r = r.min(d);
        }
        if side <= EPS {
            l = l.min(d);
        }
    }
    (
        (l.sqrt() - width / 2.).max(0.),
        (r.sqrt() - width / 2.).max(0.),
    )
}

fn score(t: &TraceInput, path: &[Point], rects: &[Rect], prefs: Settings) -> f64 {
    let (reach, fanout, weight, _) = prefs;
    let radius = crate::repulsion::repulsion_radius(fanout, reach);
    let terminals = [path[0], *path.last().unwrap()];
    let mut penalty = 0.;
    for edge in path.windows(2) {
        let d = sub(edge[1], edge[0]);
        let span = norm(d);
        if span < EPS {
            continue;
        }
        let n = normal(unit(d));
        let count = (span / (reach / 16.).clamp(0.3, 1.)).ceil().clamp(2., 192.) as usize;
        let mut charge = 0.;
        for k in 0..count {
            let q = add(edge[0], mul(d, (k as f64 + 0.5) / count as f64));
            let ramp = crate::repulsion::cost(1., 1., q, weight, &terminals, radius);
            if ramp <= 0. {
                continue;
            }
            let (left, right) = sides(q, n, rects, reach, t.3);
            let risk = (1. - left.min(right) / reach).powi(2);
            let balance = ((left - right) / reach).powi(2);
            charge += ramp * (risk + 0.25 * balance);
        }
        penalty += span * charge / count as f64;
    }
    penalty
}

fn slide(t: &TraceInput, l: Leg, axis: Point, offset: f64) -> Option<Vec<Point>> {
    let i = l.segment;
    if t.4 || i == 0 || i + 2 >= t.6.len() {
        return None;
    }
    let n = normal(axis);
    let mut p = t.6.clone();
    for (corner, end) in [(i, i - 1), (i + 1, i + 2)] {
        let ray = sub(p[corner], p[end]);
        let projection = dot(ray, n);
        if projection.abs() < 0.25 * norm(ray).max(EPS) {
            return None;
        }
        let scale = 1. + offset / projection;
        if scale < 0.15 || norm(ray) * scale < t.3.max(0.15) {
            return None;
        }
        p[corner] = add(p[end], mul(ray, scale));
    }
    if dot(sub(p[i + 1], p[i]), unit(sub(l.b, l.a))) < 0.65 * l.span
        || length(&p) > 1.06 * length(&t.6) + EPS
        || !keeps_pad_entries(t, &t.6, &p)
        || angles(&p).1 > angles(&t.6).1
        || angles(&p).0 > angles(&t.6).0
        || angles(&p).2 + 1e-6 < angles(&t.6).2 + (length(&p) - length(&t.6)).min(0.)
    {
        return None;
    }
    Some(p)
}
fn overlap(a: Leg, b: Leg) -> f64 {
    let u = a.axis;
    let (x, y) = (dot(a.a, u), dot(a.b, u));
    let (v, w) = (dot(b.a, u), dot(b.b, u));
    (x.max(y).min(v.max(w)) - x.min(y).max(v.min(w))).max(0.)
}

fn supported(path: &[Point], near: &[Leg], range: f64) -> f64 {
    let mut total = 0.;
    for w in path.windows(2) {
        let d = sub(w[1], w[0]);
        let span = norm(d);
        if span < EPS {
            continue;
        }
        let axis = unit(d);
        let leg = Leg {
            trace: 0,
            segment: 0,
            a: w[0],
            b: w[1],
            span,
            axis,
        };
        let mut credit = 0_f64;
        for &other in near {
            if cross(other.axis, axis).abs() > 0.015 {
                continue;
            }
            let distance = cross(axis, sub(other.a, w[0])).abs();
            credit = credit.max(overlap(leg, other) * (1. - distance / range).max(0.));
        }
        total += credit;
    }
    total
}

// Compare the actual pair metric for the whole affected layer, including
// the two changing leads and any neighbours that become occluded.
fn spacing_at(traces: &[TraceInput], layer: usize) -> (Option<f64>, f64) {
    let layer: Vec<_> = traces.iter().filter(|t| t.1 == layer).cloned().collect();
    Corridors::new(&layer).spacing(&layer)
}
fn preserves_pairs(base: (Option<f64>, f64), next: (Option<f64>, f64)) -> bool {
    next.1 + EPS >= base.1
        && match (base.0, next.0) {
            (Some(old), Some(new)) => new <= old + EPS,
            _ => true,
        }
}

#[allow(clippy::too_many_arguments)]
pub(super) fn finish(
    traces: &mut [TraceInput],
    vias: &[Via],
    fixed: &[FixedCopper],
    prefs: Settings,
    clearance: f64,
    reference: f64,
    ready: &Bound<'_, PyAny>,
    preview: &Bound<'_, PyAny>,
    commit: &Bound<'_, PyAny>,
    progress: Option<&Bound<'_, PyAny>>,
    sweep: usize,
    totals: &mut [(usize, usize, f64); 6],
) -> PyResult<()> {
    let (reach, _, weight, parallel) = prefs;
    if weight <= 0. || reach <= 0. || !ready.call0()?.is_truthy()? {
        return Ok(());
    }
    let start = Instant::now();
    if let Some(p) = progress {
        p.call1(("region", sweep, 2, Option::<(usize, f64, f64)>::None))?;
    }
    let all: Vec<_> = traces
        .iter()
        .enumerate()
        .flat_map(|(i, t)| trace_legs(i, t))
        .collect();
    let limit = (reach / 3.).clamp(1., 8.);
    let eligible = |l: &Leg| {
        let t = &traces[l.trace];
        !t.4 && l.segment > 0
            && l.segment + 2 < t.6.len()
            && l.span >= (8. * (clearance + t.3)).max(3.)
            && cross(l.axis, nearest_axis(l.axis)).abs() <= 0.01745
    };
    let mut seeds: Vec<_> = all.iter().copied().filter(eligible).collect();
    let weights=energy::layer_weights(traces);
    let rank=|l:&Leg| l.span*weights[&traces[l.trace].1];
    seeds.sort_by(|a, b| rank(b).total_cmp(&rank(a)));
    let mut used = HashSet::new();
    let mut proposals = Vec::new();
    let mut planned = traces.to_vec();
    let mut limits = HashMap::new();
    for t in traces.iter() {
        limits.entry(t.1).or_insert_with(|| spacing_at(traces, t.1));
    }
    let mut attempts = 0;
    let mut copper = length_all(traces);
    let mut delta = 0.;
    let mut groups = 0;
    'seed: for &seed in &seeds {
        if used.contains(&seed.trace) {
            continue;
        }
        if !ready.call0()?.is_truthy()? {
            break;
        }
        let mut members = vec![seed];
        let layer = traces[seed.trace].1;
        for &l in &seeds {
            if traces[l.trace].1 == layer
                && !used.contains(&l.trace)
                && cross(seed.axis, l.axis).abs() < 0.012
                && cross(seed.axis, sub(l.a, seed.a)).abs() < limit
                && overlap(seed, l) > 0.5 * seed.span.min(l.span)
                && !members.iter().any(|m| m.trace == l.trace)
            {
                members.push(l);
            }
        }
        // One displacement for a whole bus. Try the individual lane as a fallback.
        for count in [members.len(), 1]
            .into_iter()
            .take(if members.len() > 1 { 2 } else { 1 })
        {
            let group = &members[..count];
            let mut options = vec![];
            let near: Vec<_> = all
                .iter()
                .copied()
                .filter(|l| traces[l.trace].1 == layer && !group.iter().any(|m| m.trace == l.trace))
                .collect();
            let walls: Vec<_> = group
                .iter()
                .map(|l| nearby(&traces[l.trace], fixed, vias, reach))
                .collect();
            let base: Vec<_> = group
                .iter()
                .zip(&walls)
                .map(|(l, rects)| {
                    let t = &traces[l.trace];
                    (score(t, &t.6, rects, prefs), supported(&t.6, &near, limit))
                })
                .collect();
            let range =
                limit.min(0.45 * group.iter().map(|l| l.span).fold(f64::INFINITY, f64::min));
            for step in -12..=12 {
                if step == 0 {
                    continue;
                }
                let offset = range * step as f64 / 12.;
                let mut lines = vec![];
                let mut gain = 0.;
                let mut extra = 0.;
                let mut free = 0.;
                for ((&l, rects), &(initial, old_parallel)) in group.iter().zip(&walls).zip(&base) {
                    let t = &traces[l.trace];
                    let Some(path) = slide(t, l, seed.axis, offset) else {
                        break;
                    };
                    let change = length(&path) - length(&t.6);
                    let benefit = initial - score(t, &path, rects, prefs);
                    let lanes = supported(&path, &near, limit) - old_parallel;
                    extra += change;
                    free += benefit;
                    gain += benefit + 0.35 * parallel * lanes - 0.17 * change.max(0.);
                    lines.push((l.trace, path));
                }
                if lines.len() == count
                    && gain > 0.025
                    && free > 0.025
                    && copper + extra <= 1.06 * reference + EPS
                {
                    options.push((gain, offset, extra, free, lines));
                }
            }
            options.sort_by(|a, b| b.0.total_cmp(&a.0));
            'option: for (_, offset, extra, free, lines) in options {
                attempts += 1;
                if !ready.call0()?.is_truthy()? {
                    break 'seed;
                }
                for (i, p) in &lines {
                    let t = &traces[*i];
                    if !preview.call1((t.0, p, t.3, false, false))?.is_truthy()? {
                        continue 'option;
                    }
                }
                if parallel > 0. {
                    for (i, p) in &lines {
                        planned[*i].6 = p.clone();
                    }
                    if !preserves_pairs(limits[&layer], spacing_at(&planned, layer)) {
                        for (i, _) in &lines {
                            planned[*i].6 = traces[*i].6.clone();
                        }
                        continue 'option;
                    }
                }
                for (i, _) in &lines {
                    used.insert(*i);
                }
                proposals.push((lines, offset, free));
                copper += extra;
                continue 'seed;
            }
        }
    }
    // Preserve entire bundles on audit retry. No provisional geometry is published.
    let mut retained = length_all(traces);
    let mut stack = vec![(0, proposals.len())];
    while let Some((a, b)) = stack.pop() {
        if a == b || !ready.call0()?.is_truthy()? {
            break;
        }
        let edits: Vec<TraceEdit> = proposals[a..b]
            .iter()
            .flat_map(|(rows, _, _)| rows.iter().map(|(i, p)| (traces[*i].0, p.clone())))
            .collect();
        let difference = proposals[a..b]
            .iter()
            .flat_map(|(rows, _, _)| rows.iter())
            .map(|(i, p)| length(p) - length(&traces[*i].6))
            .sum::<f64>();
        // A split retry can lose a compensating move. Recheck the subset
        // against the original limits, starting at the actual accepted state.
        let mut candidate = traces.to_vec();
        let mut layers = std::collections::BTreeSet::new();
        for (rows, _, _) in &proposals[a..b] {
            for (i, p) in rows {
                candidate[*i].6 = p.clone();
                layers.insert(candidate[*i].1);
            }
        }
        if retained + difference <= reference * 1.06 + EPS
            && (parallel <= 0.
                || layers
                    .iter()
                    .all(|&k| preserves_pairs(limits[&k], spacing_at(&candidate, k))))
            && commit
                .call1((2, &edits, Vec::<ViaEdit>::new(), Vec::<WidthEdit>::new()))?
                .is_truthy()?
        {
            retained += difference;
            for (rows, offset, free) in &proposals[a..b] {
                groups += 1;
                delta += free;
                for (i, p) in rows {
                    traces[*i].6 = p.clone();
                }
                if let Some(report) = progress {
                    report.call1((
                        "road",
                        traces[rows[0].0].1,
                        rows.iter().map(|(i, _)| traces[*i].0).collect::<Vec<_>>(),
                        *offset,
                        *free,
                    ))?;
                }
            }
            totals[2].1 += edits.len();
        } else if b - a > 1 {
            let mid = (a + b) / 2;
            stack.extend([(mid, b), (a, mid)]);
        }
    }
    totals[2].0 += attempts;
    totals[2].2 += start.elapsed().as_secs_f64();
    if let Some(p) = progress {
        p.call1(("road_stats", seeds.len(), attempts, groups, delta))?;
    }
    Ok(())
}
fn length_all(ts: &[TraceInput]) -> f64 {
    ts.iter().map(|t| length(&t.6)).sum()
}

#[cfg(test)]
mod tests {
    use super::*;
    fn track() -> TraceInput {
        (
            4,
            1,
            3,
            0.2,
            false,
            false,
            vec![(0., 0.), (4., 4.), (16., 4.), (20., 8.)],
            (None, None),
            None,
        )
    }
    #[test]
    fn whole_layer_guards_both_parallelism_and_uniformity() {
        assert!(!preserves_pairs((Some(0.5), 12.), (Some(0.45), 11.)));
        assert!(!preserves_pairs((Some(0.5), 12.), (Some(0.51), 14.)));
        assert!(preserves_pairs((Some(0.5), 12.), (Some(0.48), 13.)));
    }
    #[test]
    fn ridge_and_symmetric_fanout_exemption() {
        let t = track();
        let walls = [[0., 0., 20., 2.], [0., 9., 20., 10.]];
        let d = sides((10., 5.5), (0., 1.), &walls, 12., 0.2);
        assert!((d.0 - d.1).abs() < EPS);
        let tiny = [(1., 1.), (2., 1.)];
        assert_eq!(score(&t, &tiny, &walls, (12., 2., 1., 0.)), 0.);
        assert!(score(&t, &tiny, &walls, (12., 0., 1., 0.)) > 0.);
    }
    #[test]
    fn wide_slide_without_reversing_leads() {
        let t = track();
        let l = trace_legs(0, &t).nth(1).unwrap();
        assert!(slide(&t, l, l.axis, 2.5).is_some());
        assert!(slide(&t, l, l.axis, 4.1).is_none());
        assert_eq!(overlap(l, l), 12.);
    }
}
