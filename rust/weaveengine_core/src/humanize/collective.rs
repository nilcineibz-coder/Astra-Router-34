//! Collective finish on displayed copper only. Each group is atomic.
use super::*;
pub(super) mod master;
#[derive(Default)]
struct Group {
    lines: Vec<(usize, Vec<Point>)>,
    holes: Vec<(usize, Point)>,
}
fn safe(t: &TraceInput, p: &[Point]) -> bool {
    let (b, a, s) = angles(&t.6);
    let (nb, na, ns) = angles(p);
    !t.4 && nb <= b
        && na <= a
        && keeps_pad_entries(t, &t.6, p)
        && p.windows(2).all(|w| dist(w[0], w[1]) > EPS)
        && length(p) - ns <= length(&t.6) - s + 1e-5
}
fn interval(l: Leg, u: Point) -> (f64, f64) {
    let x = dot(l.a, u);
    let y = dot(l.b, u);
    (x.min(y), x.max(y))
}
fn middle(l: Leg) -> Point {
    mul(add(l.a, l.b), 0.5)
}
// Intersect the proposed lane with the two existing approach lines.
// Reject a reversed approach, a new bend, or a change to either terminal.
fn fit(t: &TraceInput, l: Leg, u: Point, target: f64, limit: f64) -> Option<Vec<Point>> {
    let i = l.segment;
    if i == 0 || i + 2 >= t.6.len() || t.4 {
        return None;
    }
    let n = normal(u);
    let mut p = t.6.clone();
    for (j, k) in [(i, i - 1), (i + 1, i + 2)] {
        let v = unit(sub(p[j], p[k]));
        let den = dot(n, v);
        if den.abs() < 0.22 {
            return None;
        }
        let step = (target - dot(n, p[j])) / den;
        if step.abs() > limit || dist(p[j], p[k]) + step < 0.12 {
            return None;
        }
        p[j] = add(p[j], mul(v, step));
    }
    (dot(sub(p[i + 1], p[i]), unit(sub(l.b, l.a))) > 0.75 * l.span && safe(t, &p)).then_some(p)
}
fn buses(
    ts: &[TraceInput],
    gap: f64,
    ready: &Bound<'_, PyAny>,
    preview: &Bound<'_, PyAny>,
) -> PyResult<Vec<Group>> {
    let mut all: Vec<_> = ts
        .iter()
        .enumerate()
        .flat_map(|(i, t)| trace_legs(i, t))
        .collect();
    all.sort_by(|a, b| b.span.total_cmp(&a.span));
    let mut used = HashSet::new();
    let mut groups = vec![];
    for (id, &seed) in all.iter().enumerate() {
        if id % 32 == 0 && !ready.call0()?.is_truthy()? {
            break;
        }
        if used.contains(&seed.trace) {
            continue;
        }
        let mut u = seed.axis;
        let (x, y) = interval(seed, u);
        let mut row = vec![seed];
        // Axial orientation tensor (double angles avoid cancellation for reversed wires).
        let mut axis = mul((u.0*u.0-u.1*u.1,2.*u.0*u.1),2.*seed.span);

        for &l in &all {
            if ts[l.trace].1 != ts[seed.trace].1
                || used.contains(&l.trace)
                || cross(u, l.axis).abs() > 0.19
            {
                continue;
            }
            let (a, b) = interval(l, u);
            let overlap = y.min(b) - x.max(a);
            let d = cross(u, sub(middle(l), middle(seed))).abs();
            if overlap < 0.5 * seed.span.min(l.span)
                || d > (0.25 * overlap).clamp(2.5, 4.5)
                || row.iter().any(|v| v.trace == l.trace)
            {
                continue;
            }
            let (c, s) = l.axis;
            axis = add(axis, mul((c * c - s * s, 2. * s * c), overlap / (0.5 + d)));

            row.push(l);
        }
        if row.len() < 2 {
            continue;
        }
        let angle = axis.1.atan2(axis.0) * 0.5;
        let field = (angle.cos(), angle.sin());
        let snap = nearest_axis(field);
        u = if cross(field, snap).abs() < 0.13 {
            snap
        } else if octilinear(seed.axis) {
            seed.axis
        } else {
            field
        };
        let n = normal(u);
        let offset = |l: &Leg| dot(middle(*l), n);
        row.sort_by(|a, b| offset(a).total_cmp(&offset(b)));
        let gaps: Vec<_> = row
            .windows(2)
            .map(|w| offset(&w[1]) - offset(&w[0]) - (ts[w[0].trace].3 + ts[w[1].trace].3) * 0.5)
            .collect();
        let mean = gaps.iter().sum::<f64>() / gaps.len() as f64;
        let targets = crate::collective20::lanes(&row.iter().map(offset).collect::<Vec<_>>(), &gaps, gap, mean);
        let mut group = Group::default();
        let mut last_offset = None;
        for (i, &l) in row.iter().enumerate() {
            let t = &ts[l.trace];
            let here = offset(&l);
            let target = targets[i];
            let shift = if mean >= gap && gaps.iter().all(|&g| g >= gap - 1e-6) {
                (target - here).clamp(-0.32, 0.32)
            } else {
                0.
            };
            let error = cross(l.axis, u).abs();
            let mut final_position = here;
            for f in [1., 0.5, 0.] {
                let off = shift * f;
                if (off.abs() < 0.015 && error < 0.0001) || error > 0.2 {
                    continue;
                }
                let Some(p) = fit(t, l, u, here + off, 0.85) else {
                    continue;
                };
                let turn_gain = error * l.span;
                let spacing_gain = (target - here).abs() - (target - here - off).abs();
                let cost = length(&p) - length(&t.6) + 0.12 * off.abs();
                if cost >= turn_gain * 2. + spacing_gain
                    || !preview.call1((t.0, &p, t.3, false, false))?.is_truthy()?
                {
                    continue;
                }
                group.lines.push((l.trace, p));
                final_position += off;
                break;
            }
            if let Some(prev) = last_offset {
                if final_position <= prev {
                    group.lines.clear();
                    break;
                }
            }
            last_offset = Some(final_position);
        }
        if !group.lines.is_empty() {
            let pos = |l: &Leg| {
                group
                    .lines
                    .iter()
                    .find(|(i, _)| *i == l.trace)
                    .map_or(offset(l), |(_, p)| {
                        dot(mul(add(p[l.segment], p[l.segment + 1]), 0.5), n)
                    })
            };
            let variance = |g: f64| (g - mean).powi(2);
            let after = row
                .windows(2)
                .zip(&gaps)
                .map(|(w, g)| variance(g + pos(&w[1]) - pos(&w[0]) - offset(&w[1]) + offset(&w[0])))
                .sum::<f64>();
            if after <= gaps.iter().map(|g| variance(*g)).sum::<f64>() + 1e-8 {
                used.extend(row.iter().map(|l| l.trace));
                groups.push(group);
            }
        }
    }
    Ok(groups)
}
fn axes() -> [Point; 4] {
    [(1., 0.), (0., 1.), unit((1., 1.)), unit((1., -1.))]
}
fn aligned(a: Point, b: Point) -> bool {
    dist(a, b) < 5. && axes().iter().any(|&n| dot(n, sub(a, b)).abs() < 0.001)
}
fn count(vs: &[Via]) -> usize {
    vs.iter()
        .enumerate()
        .map(|(i, v)| vs[..i].iter().filter(|w| aligned(w.2, v.2)).count())
        .sum()
}
fn rows(
    ts: &[TraceInput],
    vs: &[Via],
    ready: &Bound<'_, PyAny>,
    preview: &Bound<'_, PyAny>,
) -> PyResult<Vec<Group>> {
    let mut choices = vec![];
    for (i, v) in vs.iter().enumerate() {
        for n in axes() {
            let ids: Vec<_> = vs
                .iter()
                .enumerate()
                .filter(|(_, w)| dist(v.2, w.2) < 4. && dot(n, sub(w.2, v.2)).abs() <= 0.22)
                .map(|(j, _)| j)
                .collect();
            if ids.len() >= 2
                && ids
                    .iter()
                    .any(|&j| !vs[j].4 && dot(n, sub(vs[j].2, v.2)).abs() > 0.001)
            {
                choices.push((i, n, ids))
            }
        }
    }
    choices.sort_by_key(|c| std::cmp::Reverse(c.2.len()));
    let mut used = HashSet::new();
    let mut occupied = HashSet::new();
    let mut out = vec![];
    let mut current = vs.to_vec();
    for (i, n, ids) in choices {
        if !ready.call0()?.is_truthy()? {
            break;
        }
        if ids.iter().any(|k| used.contains(k)) {
            continue;
        }
        let center = ids.iter().map(|&k| dot(n, vs[k].2)).sum::<f64>() / ids.len() as f64;
        let mut best = 0.;
        let mut proposal = None;
        for target in [dot(n, vs[i].2), center] {
            let mut g = Group::default();
            let mut cost = 0.;
            for &k in &ids {
                let v = vs[k];
                let dx = target - dot(n, v.2);
                if v.4 || dx.abs() < 0.001 || dx.abs() > 0.7 * v.3 {
                    continue;
                }
                let at = add(v.2, mul(n, dx));
                // Check the whole drill and annulus before reserving the row.
                // Another anchor may work even when the centroid does not.
                if !preview.call1((v.0, at, v.3, true, false, true))?.is_truthy()? {
                    continue;
                }
                let Some(lines) = via_proposal(v, at, ts) else {
                    continue;
                };
                let mut edits = vec![];
                let mut penalty = dx.abs();
                for (wire, p) in &lines {
                    let j = ts.binary_search_by_key(wire, |t| t.0).unwrap();
                    let t = &ts[j];
                    if occupied.contains(&j)
                        || g.lines.iter().any(|e| e.0 == j)
                        || !safe(t, p)
                        || !preview.call1((*wire, p, t.3, true, false))?.is_truthy()?
                    {
                        break;
                    }
                    edits.push((j, p.clone()));
                    penalty += (length(p) - length(&t.6)).max(0.);
                }
                if edits.len() == lines.len() {
                    cost += penalty;
                    g.lines.extend(edits);
                    g.holes.push((k, at));
                }
            }
            if g.holes.is_empty() {
                continue;
            }
            let mut gain = 0i32;
            for &(k, at) in &g.holes {
                let old = current[k].2;
                for (j, w) in current.iter().enumerate() {
                    if j == k {
                        continue;
                    }
                    gain += aligned(w.2, at) as i32 - aligned(w.2, old) as i32;
                }
                current[k].2 = at;
            }
            for &(k, _) in &g.holes {
                current[k] = vs[k]
            }
            let score = gain as f64 - 1.5 * cost;
            if score > best {
                best = score;
                proposal = Some(g)
            }
        }
        if let Some(g) = proposal {
            used.extend(ids);
            occupied.extend(g.lines.iter().map(|e| e.0));
            for &(k, at) in &g.holes {
                current[k].2 = at
            }
            out.push(g)
        }
    }
    Ok(out)
}

fn submit(
    gs: &[Group],
    ts: &mut [TraceInput],
    vs: &mut [Via],
    ready: &Bound<'_, PyAny>,
    commit: &Bound<'_, PyAny>,
    depth: usize,
) -> PyResult<usize> {
    if gs.is_empty() || !ready.call0()?.is_truthy()? {
        return Ok(0);
    }
    let mut next = ts.to_vec();
    let mut holes = vs.to_vec();
    let mut edits = vec![];
    let mut moves = vec![];
    for g in gs {
        for (i, p) in &g.lines {
            next[*i].6 = p.clone();
            edits.push((ts[*i].0, p.clone()));
        }
        for &(k, x) in &g.holes {
            holes[k].2 = x;
            moves.push((vs[k].0, Some(x)));
        }
    }
    let a = metrics(ts, vs);
    let b = metrics(&next, &holes);
    if b.11 + EPS >= a.11
        && b.4 <= a.4
        && b.6 <= a.6
        && b.1 <= a.1 + EPS
        && b.3 + EPS >= a.3
        && b.10 <= a.10
        && count(&holes) >= count(vs)
        && commit
            .call1((7, &edits, &moves, Vec::<WidthEdit>::new()))?
            .is_truthy()?
    {
        ts.clone_from_slice(&next);
        vs.clone_from_slice(&holes);
        return Ok(gs.len());
    }
    if depth == 0 || gs.len() == 1 {
        return Ok(0);
    }
    let (left, right) = gs.split_at(gs.len() / 2);
    Ok(submit(left, ts, vs, ready, commit, depth - 1)?
        + submit(right, ts, vs, ready, commit, depth - 1)?)
}
pub(super) fn run(
    ts: &mut [TraceInput],
    vs: &mut [Via],
    enable: [bool; 6],
    gap: f64,
    ready: &Bound<'_, PyAny>,
    preview: &Bound<'_, PyAny>,
    commit: &Bound<'_, PyAny>,
    progress: Option<&Bound<'_, PyAny>>,
) -> PyResult<Phase> {
    let begin = Instant::now();
    let mut tested = 0;
    let mut accepted = 0;
    for phase in [2, 4] {
        if !enable[phase] || !ready.call0()?.is_truthy()? {
            continue;
        }
        let old = count(vs);
        let gs = if phase == 2 {
            buses(ts, gap, ready, preview)?
        } else {
            rows(ts, vs, ready, preview)?
        };
        let ok = submit(&gs, ts, vs, ready, commit, 5)?;
        if let Some(p) = progress {
            p.call1(("collective", phase, gs.len(), ok, old, count(vs)))?;
        }
        tested += gs.len();
        accepted += ok;
    }
    Ok((7, tested, accepted, begin.elapsed().as_secs_f64()))
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rows_count_once() {
        let mut v = vec![
            (1, 1, (0., 0.), 0.3, false),
            (2, 2, (1., 0.), 0.3, true),
            (3, 3, (2., 0.12), 0.3, false),
        ];
        assert_eq!(count(&v), 1);
        v[2].2 .1 = 0.;
        assert_eq!(count(&v), 3);
        assert!(aligned((0., 0.), (2., -2.)));
        assert!(!aligned((0., 0.), (8., 0.)));
    }
    #[test]
    fn lane_keeps_endpoints() {
        let mut t = (
            1,
            0,
            2,
            0.2,
            false,
            false,
            vec![(0., 0.), (1., 1.), (6., 1.1), (7., 0.1)],
            (None, None),
            None,
        );
        let l = trace_legs(0, &t).find(|l| l.segment == 1).unwrap();
        let p = fit(&t, l, (1., 0.), 1.05, 0.4).unwrap();
        assert_eq!((p[0], p[3]), (t.6[0], t.6[3]));
        assert!((p[1].1 - p[2].1).abs() < EPS);
        t.4 = true;
        assert!(fit(&t, l, (1., 0.), 1.05, 0.4).is_none());
    }
}
