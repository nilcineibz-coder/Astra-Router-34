//! Coordinated, gate-preserving finishing. Distances and costs use mm.
use super::*;
#[path = "compass.rs"]
pub(super) mod compass;

const INV: f64 = std::f64::consts::FRAC_1_SQRT_2;
const AXES: [Point; 4] = [(1., 0.), (INV, INV), (0., 1.), (-INV, INV)];

pub(super) fn row_error(vias: &[Via]) -> f64 {
    let mut count = 0;
    let mut missed = 0;
    for v in vias.iter().filter(|v| !v.4) {
        let mut neighbors = 0;
        let mut votes = [0usize; 4];
        for u in vias {
            let d = sub(v.2, u.2);
            if u.0 == v.0 || dot(d, d) > (8. * (v.3 + u.3)).powi(2) {
                continue;
            }
            neighbors += 1;
            for (i, a) in AXES.iter().enumerate() {
                if dot(*a, d).abs() < 0.01 {
                    votes[i] += 1;
                }
            }
        }
        if neighbors >= 2 {
            count += 1;
            missed += usize::from(votes.iter().all(|&n| n < 2));
        }
    }
    missed as f64 / count.max(1) as f64
}

// Dimensionless penalties. Normalize length against the original routed copper,
// not against a moving incumbent. Small geometry deltas cannot change the rules.
pub(super) fn score(m: &Metrics, vias: &[Via], reference: f64, clearance: f64) -> f64 {
    let length = m.8.max(EPS);
    let gap = m.10.unwrap_or(0.);
    let bends = m.1 + 2. * m.4 as f64 / (m.7.max(1) as f64);
    0.25 * bends / (bends + 3.)
        + 0.20 * (1. - m.3 / 100.).max(0.)
        + 0.20 * (1. - (m.11 / length).min(1.))
        + 0.15 * gap / (gap + clearance.max(EPS))
        + 0.10 * row_error(vias)
        + 0.05 * length / (length + reference.max(EPS))
        + 0.05 * m.6 as f64 / m.7.max(1) as f64
}

fn octilinear(
    t: &TraceInput,
    ready: &Bound<'_, PyAny>,
    preserves: &impl Fn(usize, usize, &[Point]) -> bool,
    i: usize,
    preview: &Bound<'_, PyAny>,
    tries: &mut usize,
) -> PyResult<Option<Vec<Point>>> {
    let mut p = t.6.clone();
    let mut end = p.len() - 1;
    let mut changed = false;
    // Work backwards so replacing a subsequence never invalidates the next index.
    while end >= 2 {
        if !ready.call0()?.is_truthy()? {
            break;
        }
        let mut choices = Vec::new();
        for start in end.saturating_sub(5)..end - 1 {
            let (a, b) = (p[start], p[end]);
            let delta = sub(b, a);
            if norm(delta) < EPS {
                continue;
            }
            let old = &p[start..=end];
            let (turns, _, aligned) = angles(old);
            let span = length(old);
            if turns <= 1 && aligned >= span - EPS {
                continue;
            }
            let mut propose = |part: Vec<Point>| {
                let len = length(&part);
                let (new, _, square) = angles(&part);
                if len > span * 1.06 + EPS
                    || new > turns
                    || (new == turns && square <= aligned + EPS)
                {
                    return;
                }
                // Prefer long runs on the heading grid and fewer corners.
                let gain =
                    (turns as f64 - new as f64) * t.3 + (square - aligned) - 0.5 * (len - span);
                if gain > EPS {
                    choices.push((gain, start, part));
                }
            };
            propose(vec![a, b]);
            for axis in AXES {
                for exit in AXES {
                    let den = cross(axis, exit);
                    if den.abs() < EPS {
                        continue;
                    }
                    let k = add(a, mul(axis, cross(delta, exit) / den));
                    if dist(a, k).min(dist(k, b)) < t.3 * 0.25 || dot(sub(k, a), sub(b, k)) < -EPS {
                        continue;
                    }
                    propose(vec![a, k, b]);
                }
            }
        }
        choices.sort_by(|a, b| b.0.total_cmp(&a.0));
        let old = angles(&p);
        for (_, start, part) in choices.into_iter().take(8) {
            let mut trial = p.clone();
            trial.splice(start..=end, part);
            let new = angles(&trial);
            if new.0 > old.0
                || !compass::preserves_headings(&p, &trial)
                || new.1 > old.1
                || !keeps_pad_entries(t, &p, &trial)
                || length(&trial) > length(&t.6) * 1.04 + EPS
            {
                continue;
            }
            *tries += 1;
            if !preserves(i, t.1, &trial)
                || !preview
                    .call1((t.0, &trial, t.3, false, false))?
                    .is_truthy()?
            {
                continue;
            }
            p = trial;
            changed = true;
            end = start + 1;
            break;
        }
        end -= 1;
    }
    Ok(changed.then_some(p))
}

// A family shares a longitudinal interval. Space copper edges, not centre lines.
// Keep the two outside lane centres as the available envelope.
#[cfg(test)]
fn families(traces: &[TraceInput], clearance: f64) -> Vec<Vec<TraceEdit>> {
    bundles(traces, clearance, &[], &[], false)
}

// Project obstacles onto the transverse axis only where every lane overlaps.
// Finite support avoids pulling the bus across a large unused part of the board.
fn center_offset(
    group: &[Leg],
    axis: Point,
    traces: &[TraceInput],
    all: &[Leg],
    fixed: &[FixedCopper],
    vias: &[Via],
    gap: f64,
) -> f64 {
    let n = normal(axis);
    let layer = traces[group[0].trace].1;
    let mut lo = f64::NEG_INFINITY;
    let mut hi = f64::INFINITY;
    for l in group {
        lo = lo.max(dot(l.a, axis).min(dot(l.b, axis)));
        hi = hi.min(dot(l.a, axis).max(dot(l.b, axis)));
    }
    if hi - lo < 2. * gap {
        return 0.;
    }
    let edge = |l: &Leg| dot(mul(add(l.a, l.b), 0.5), n);
    let first = group[0];
    let last = *group.last().unwrap();
    let low = edge(&first) - 0.5 * traces[first.trace].3;
    let high = edge(&last) + 0.5 * traces[last.trace].3;
    let cap = gap.max(traces[first.trace].3);
    let mut left = 3. * cap;
    let mut right = left;
    let mut wall = |points: &[Point], radius: f64| {
        let mut a = f64::INFINITY;
        let mut b = -a;
        let mut c = a;
        let mut d = b;
        for &p in points {
            a = a.min(dot(p, axis));
            b = b.max(dot(p, axis));
            c = c.min(dot(p, n));
            d = d.max(dot(p, n));
        }
        if b + radius < lo || a - radius > hi {
            return;
        }
        if d <= low {
            left = left.min((low - d - radius - gap).max(0.));
        } else if c >= high {
            right = right.min((c - high - radius - gap).max(0.));
        } else {
            left = 0.;
            right = 0.;
        }
    };
    for l in all {
        if traces[l.trace].1 == layer && !group.iter().any(|g| g.trace == l.trace) {
            wall(&[l.a, l.b], traces[l.trace].3 / 2.);
        }
    }
    for (layers, [x, y, u, v]) in fixed {
        if layers.contains(&layer) {
            wall(&[(*x, *y), (*u, *y), (*x, *v), (*u, *v)], 0.);
        }
    }
    for via in vias {
        wall(&[via.2], via.3);
    }
    ((right - left) * 0.5).clamp(-cap, cap)
}

fn bundles(
    traces: &[TraceInput],
    clearance: f64,
    fixed: &[FixedCopper],
    vias: &[Via],
    collective: bool,
) -> Vec<Vec<TraceEdit>> {
    let obstacles = if collective { legs(traces) } else { vec![] };
    let mut all: Vec<_> = traces
        .iter()
        .enumerate()
        .filter(|(_, t)| !t.4)
        .flat_map(|(i, t)| {
            trace_legs(i, t).filter(move |l| l.segment > 0 && l.segment + 2 < t.6.len())
        })
        .collect();
    all.sort_by(|a, b| b.span.total_cmp(&a.span));
    let mut taken = HashSet::new();
    let mut out = vec![];
    for &seed in &all {
        if taken.contains(&seed.trace) {
            continue;
        }
        let mut members = vec![seed];
        for &l in &all {
            if !taken.contains(&l.trace)
                && adjacent(seed, l, traces).is_some()
                && !members.iter().any(|m| m.trace == l.trace)
            {
                members.push(l);
            }
        }
        if members.len() < (if collective { 2 } else { 3 }) {
            continue;
        }
        let grid = nearest_axis(seed.axis);
        let axis = if cross(grid, seed.axis).abs() < 0.025 {
            grid
        } else {
            seed.axis
        };
        let pos = |l: &Leg| dot(mul(add(l.a, l.b), 0.5), normal(axis));
        members.sort_by(|a, b| pos(a).total_cmp(&pos(b)));
        let first = pos(&members[0]);
        let widths: Vec<_> = members.iter().map(|l| traces[l.trace].3).collect();
        let Some(centers) =
            energy::centers(&widths, first, pos(members.last().unwrap()), clearance)
        else {
            continue;
        };
        let offset = if collective {
            center_offset(&members, axis, traces, &obstacles, fixed, vias, clearance)
        } else {
            0.
        };
        for bias in [offset, 0.]
            .into_iter()
            .take(if offset.abs() > EPS { 2 } else { 1 })
        {
            for factor in [1., 0.5, 0.25] {
                let mut edits = vec![];
                for (l, &center) in members.iter().zip(&centers) {
                    let t = &traces[l.trace];
                    let shift = factor * (center + bias - pos(l));
                    if let Some(path) = corridors::slide(t, &t.6, *l, axis, shift) {
                        edits.push((t.0, path));
                    }
                }
                if !edits.is_empty() {
                    out.push(edits);
                }
            }
        }
        taken.extend(members.iter().map(|l| l.trace));
    }
    out
}

// Allow a row to emerge even when no pair was exactly aligned to begin with.
fn rows(traces: &[TraceInput], vias: &[Via]) -> Vec<(Vec<TraceEdit>, Vec<ViaEdit>)> {
    let mut out = Vec::new();
    let mut seen = std::collections::BTreeSet::new();
    for &v in vias.iter().filter(|v| !v.4) {
        for (axis,n) in AXES.into_iter().enumerate() {
            let mut peers: Vec<_> = vias
                .iter()
                .filter(|u| {
                    dist(u.2, v.2) < 10. * (v.3 + u.3)
                        && dot(sub(v.2, u.2), n).abs() < 0.60 * v.3.min(u.3)
                })
                .collect();
            if peers.len() < 3 || !seen.insert((axis,peers.iter().map(|p|p.0).collect::<Vec<_>>())) {
                continue;
            }
            peers.sort_by(|a, b| dot(a.2, n).total_cmp(&dot(b.2, n)));
            let target = peers
                .iter()
                .find(|u| u.4)
                .map_or_else(|| crate::plan21::row_axis(&peers.iter().map(|p|dot(p.2,n)).collect::<Vec<_>>()), |u| dot(u.2, n));
            let mut edits = vec![];
            let mut moves = vec![];
            for u in peers {
                let delta = target - dot(u.2, n);
                if u.4 || delta.abs() < 0.005 || delta.abs() > 0.55 * u.3 {
                    continue;
                }
                let at = add(u.2, mul(n, delta));
                if let Some(lines) = via_proposal(*u, at, traces) {
                    for (id, path) in lines {
                        if let Some((_, prior)) =
                            edits.iter_mut().find(|e: &&mut TraceEdit| e.0 == id)
                        {
                            let j = if dist(path[0], at) < EPS {
                                0
                            } else {
                                path.len() - 1
                            };
                            prior[j] = at;
                        } else {
                            edits.push((id, path));
                        }
                    }
                    moves.push((u.0, Some(at)));
                }
            }
            if !moves.is_empty() {
                out.push((edits, moves));
            }
        }
    }
    out
}

#[allow(clippy::too_many_arguments)]
pub(super) fn organize(
    traces: &mut Vec<TraceInput>,
    vias: &mut Vec<Via>,
    index: &HashMap<i64, usize>,
    enabled: [bool; 6],
    arc: bool,
    clearance: f64,
    reference: f64,
    fixed: &[FixedCopper],
    clock: Instant,
    budget: f64,
    preserves: &impl Fn(usize, usize, &[Point]) -> bool,
    ready: &Bound<'_, PyAny>,
    preview: &Bound<'_, PyAny>,
    commit: &Bound<'_, PyAny>,
    progress: Option<&Bound<'_, PyAny>>,
    reconstruct: bool,
    sweep: usize,
    totals: &mut [(usize, usize, f64); 6],
    ran: &mut [bool; 6],
) -> PyResult<HashSet<usize>> {
    let mut touched = HashSet::new();
    for (phase, grid) in [(1, false), (1, true), (2, false), (VIA_PHASE, false)] {
        // Protect a first turn for each family. Subsequent sweeps share
        // unused time. The end-to-end deadline is checked again by the host.
        let limit = if reconstruct && sweep == 1 {
            match phase {
                1 => 0.20,
                2 => 0.50,
                _ => 0.70,
            }
        } else {
            1.
        };
        let expired = || clock.elapsed().as_secs_f64() >= budget * limit;
        if expired() || !enabled[phase] || arc || !ready.call0()?.is_truthy()? {
            continue;
        }
        if let Some(p) = progress {
            p.call1(("region", sweep, phase, Option::<(usize, f64, f64)>::None))?;
        }
        let start = Instant::now();
        ran[phase] = true;
        let mut proposed = Vec::new();
        let mut moves = Vec::new();
        let mut used = HashSet::new();
        let mut moved = HashSet::new();
        let mut tries = 0;
        if phase == 1 {
            let mut lanes = if grid { legs(traces) } else { vec![] };
            let order = if reconstruct {
                energy::priority(traces, clearance)
            } else {
                (0..traces.len()).collect()
            };
            for i in order {
                if expired() {
                    break;
                }
                let t = &traces[i];
                if t.4 || t.6.len() < 2 || (!grid && t.6.len() < 3) {
                    continue;
                }
                if !ready.call0()?.is_truthy()? {
                    break;
                }
                let candidate = if grid {
                    let nearby: Vec<_> = lanes
                        .iter()
                        .copied()
                        .filter(|l| {
                            l.trace != i
                                && traces[l.trace].1 == t.1
                                && t.6.windows(2).any(|p| {
                                    distance_segment(l.a, p[0], p[1])
                                        .min(distance_segment(p[0], l.a, l.b))
                                        <= 3.
                                })
                        })
                        .collect();
                    compass::rebuild(
                        t,
                        &nearby,
                        ready,
                        preserves,
                        i,
                        preview,
                        &mut tries,
                        reconstruct,
                    )?
                } else {
                    octilinear(t, ready, preserves, i, preview, &mut tries)?
                };
                if let Some(path) = candidate {
                    if preview.call1((t.0, &path, t.3, false, true))?.is_truthy()? {
                        if grid {
                            lanes.retain(|l| l.trace != i);
                            let mut updated = t.clone();
                            updated.6 = path.clone();
                            lanes.extend(trace_legs(i, &updated));
                        }
                        proposed.push((t.0, path));
                    }
                }
            }
        } else {
            let groups = if phase == 2 {
                bundles(traces, clearance, fixed, vias, reconstruct)
                    .into_iter()
                    .map(|lines| (lines, vec![]))
                    .collect()
            } else {
                rows(traces, vias)
            };
            'groups: for (lines, changes) in groups {
                if expired() {
                    break;
                }
                if !ready.call0()?.is_truthy()? {
                    break;
                }
                if lines.iter().any(|e| used.contains(&e.0))
                    || changes.iter().any(|e| moved.contains(&e.0))
                {
                    continue;
                }
                tries += 1;
                for (id, path) in &lines {
                    let i = index[id];
                    let t = &traces[i];
                    if !preserves(i, t.1, path)
                        || !keeps_pad_entries(t, &t.6, path)
                        || angles(path).1 > angles(&t.6).1
                        || !preview
                            .call1((*id, path, t.3, phase == VIA_PHASE, false))?
                            .is_truthy()?
                    {
                        continue 'groups;
                    }
                }
                used.extend(lines.iter().map(|e| e.0));
                moved.extend(changes.iter().map(|e| e.0));
                proposed.extend(lines);
                moves.extend(changes);
            }
        }
        totals[phase].0 += tries;
        if !proposed.is_empty() {
            let mut trial = traces.clone();
            let mut trial_vias = vias.clone();
            for (id, path) in &proposed {
                trial[index[id]].6 = path.clone();
            }
            for (id, at) in &moves {
                if let Some(v) = trial_vias.iter_mut().find(|v| v.0 == *id) {
                    v.2 = at.unwrap();
                }
            }
            let old = metrics(traces, vias);
            let new = metrics(&trial, &trial_vias);
            let better = if reconstruct {
                new.4 <= old.4
                    && new.8 <= reference * 1.06
                    && energy::energy(&trial, &trial_vias, &new, reference, clearance) + EPS
                        < energy::energy(traces, vias, &old, reference, clearance)
            } else {
                compass::better(&new, &old, reference * 1.04, &trial_vias, vias)
            };
            if let Some(p) = progress {
                p.call1((
                    "organizer",
                    phase,
                    tries,
                    proposed.len(),
                    moves.len(),
                    better,
                ))?;
            }
            if better
                && ready.call0()?.is_truthy()?
                && commit
                    .call1((phase, &proposed, &moves, Vec::<WidthEdit>::new()))?
                    .is_truthy()?
            {
                totals[phase].1 += proposed.len() + moves.len();
                touched.extend(proposed.iter().map(|e| index[&e.0]));
                *traces = trial;
                *vias = trial_vias;
            } else if reconstruct && (phase == VIA_PHASE || phase == 2) {
                // Divide a refused batch. Rebuild both ends from the last accepted
                // geometry each time, including lines shared by two moved vias.
                let count = if phase == VIA_PHASE {
                    moves.len()
                } else {
                    proposed.len()
                };
                let mut pending = vec![];
                if count > 1 {
                    pending.extend([(count / 2, count), (0, count / 2)]);
                }
                while let Some((a, b)) = pending.pop() {
                    if expired() {
                        break;
                    }
                    if !ready.call0()?.is_truthy()? {
                        break;
                    }
                    let mut next = traces.clone();
                    let mut holes = vias.clone();
                    let mut ids = vec![];
                    let mut valid = true;
                    let subset = if phase == VIA_PHASE {
                        &moves[a..b]
                    } else {
                        &moves[0..0]
                    };
                    if phase == VIA_PHASE {
                        for &(id, to) in subset {
                            let via = holes.iter_mut().find(|v| v.0 == id).unwrap();
                            let Some(lines) = via_proposal(*via, to.unwrap(), &next) else {
                                valid = false;
                                break;
                            };
                            for (key, p) in lines {
                                next[index[&key]].6 = p;
                                ids.push(key);
                            }
                            via.2 = to.unwrap();
                        }
                    } else {
                        for (key, p) in &proposed[a..b] {
                            next[index[key]].6 = p.clone();
                            ids.push(*key);
                        }
                    }
                    ids.sort_unstable();
                    ids.dedup();
                    let mut lines = vec![];
                    for id in ids {
                        let i = index[&id];
                        let t = &traces[i];
                        let p = &next[i].6;
                        if !preserves(i, t.1, p)
                            || !keeps_pad_entries(t, &t.6, p)
                            || angles(p).1 > angles(&t.6).1
                            || !preview
                                .call1((id, p, t.3, phase == VIA_PHASE, false))?
                                .is_truthy()?
                        {
                            valid = false;
                            break;
                        }
                        lines.push((id, p.clone()));
                    }
                    let mut accepted = false;
                    if valid && !lines.is_empty() {
                        let base = metrics(traces, vias);
                        let m = metrics(&next, &holes);
                        if m.4 <= base.4
                            && m.8 <= reference * 1.06
                            && energy::energy(&next, &holes, &m, reference, clearance) + EPS
                                < energy::energy(traces, vias, &base, reference, clearance)
                            && ready.call0()?.is_truthy()?
                        {
                            accepted = commit
                                .call1((phase, &lines, subset.to_vec(), Vec::<WidthEdit>::new()))?
                                .is_truthy()?;
                        }
                    }
                    if accepted {
                        totals[phase].1 += lines.len() + subset.len();
                        touched.extend(lines.iter().map(|e| index[&e.0]));
                        *traces = next;
                        *vias = holes;
                    } else if b - a > 1 {
                        let mid = (a + b) / 2;
                        pending.extend([(mid, b), (a, mid)]);
                    }
                }
            } else if !better && phase == 1 {
                // Discard local preview entries without sending an unaudited edit.
                for (id, _) in &proposed {
                    let t = &traces[index[id]];
                    preview.call1((*id, &t.6, t.3, false, true))?;
                }
            }
        }
        totals[phase].2 += start.elapsed().as_secs_f64();
    }
    Ok(touched)
}

#[cfg(test)]
mod tests {
    use super::*;
    fn line(id: i64, p: Vec<Point>) -> TraceInput {
        (id, 0, id, 0.2, false, false, p, (None, None), None)
    }
    #[test]
    fn centers_bus_between_asymmetric_obstacles() {
        let ts: Vec<_> = [0., 0.7, 1.4]
            .into_iter()
            .enumerate()
            .map(|(i, y)| {
                line(
                    i as i64,
                    vec![(0., y - 1.), (0., y), (10., y), (10., y + 1.)],
                )
            })
            .collect();
        let group: Vec<_> = legs(&ts).into_iter().filter(|l| l.segment == 1).collect();
        let obstacle = vec![(vec![ts[0].1], [2., -2., 8., -0.36])];
        let axis = (1., 0.);
        let shift = center_offset(&group, axis, &ts, &legs(&ts), &obstacle, &[], 0.2);
        assert!(shift > 0. && shift <= 0.2);
        assert_eq!(
            center_offset(&group, axis, &ts, &legs(&ts), &[], &[], 0.2),
            0.
        );
    }
    #[test]
    fn lanes_keep_ends_and_equalize_copper() {
        let ts: Vec<_> = [0., 0.54, 1.45, 2.1]
            .into_iter()
            .enumerate()
            .map(|(i, y)| {
                line(
                    i as i64,
                    vec![(0., y - 0.7), (0., y), (10., y), (10., y + 0.7)],
                )
            })
            .collect();
        let edits = families(&ts, 0.2);
        assert!(!edits.is_empty());
        for (i, path) in &edits[0] {
            assert_eq!(path[0], ts[*i as usize].6[0]);
            assert_eq!(path[3], ts[*i as usize].6[3]);
            assert!((path[1].1 - 0.7 * (*i as f64)).abs() < 1e-6);
        }
        assert!(families(&ts, 0.6).is_empty());
    }
    #[test]
    fn row_moves_both_copper_and_holes() {
        let v = vec![
            (0, 0, (0., 0.), 0.3, false),
            (1, 1, (1., 0.03), 0.3, false),
            (2, 2, (2., -0.02), 0.3, false),
        ];
        let ts: Vec<_> = v
            .iter()
            .map(|t| line(t.0, vec![t.2, (t.2 .0, 2.)]))
            .collect();
        let changes = rows(&ts, &v);
        let (w, h) = &changes[0];
        assert_eq!(h.len(), 2);
        for (id, pos) in h {
            assert_eq!(pos.unwrap(), w.iter().find(|s| s.0 == *id).unwrap().1[0]);
        }
        assert!(row_error(&v) > 0.);
        let mut fixed = ts;
        for t in &mut fixed {
            t.4 = true;
        }
        assert!(rows(&fixed, &v).is_empty());
    }
    #[test]
    fn score_prefers_direct_run() {
        let cost = |p| score(&metrics(&[line(1, p)], &[]), &[], 10., 0.2);
        assert!(cost(vec![(0., 0.), (10., 0.)]) < cost(vec![(0., 0.), (5., 1.), (10., 0.)]));
    }
}
