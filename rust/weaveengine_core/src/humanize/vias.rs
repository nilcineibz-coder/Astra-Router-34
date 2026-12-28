//! Final via rows and corridors. The caller owns the physical audit and the
//! original gate signatures. No coordinates are installed before its verdict.
use super::*;

type Room = (usize, f64);

fn normals() -> [Point; 4] {
    [(1., 0.), (0., 1.), unit((1., 1.)), unit((1., -1.))]
}

fn rows(window: &ViaWindow<'_>, at: Point) -> [usize; 4] {
    normals().map(|n| {
        window
            .neighbors
            .iter()
            .filter(|v| dot(sub(v.2, at), n).abs() <= EPS)
            .count()
    })
}

// Snap to actual rows, including diagonals. A single neighbour is not a
// reliable direction. The movement budget scales with the local pitch.
fn row_targets(window: &ViaWindow<'_>) -> Vec<Point> {
    let at = window.via.2;
    let limit = window.via.3.min(window.width + window.clearance);
    let mut out = vec![];
    for n in normals() {
        let mut offsets: Vec<_> = window
            .neighbors
            .iter()
            .map(|v| dot(sub(v.2, at), n))
            .filter(|d| d.abs() <= limit && d.abs() > EPS)
            .collect();
        offsets.sort_by(f64::total_cmp);
        let mut best = (1usize, 0.);
        let mut start = 0;
        for end in 0..offsets.len() {
            while offsets[end] - offsets[start] > EPS {
                start += 1;
            }
            let count = end + 1 - start;
            if count > best.0 || (count == best.0 && offsets[start].abs() < f64::abs(best.1)) {
                best = (count, offsets[start]);
            }
        }
        if best.0 >= 2 {
            out.push(add(at, mul(n, best.1)));
        }
    }
    out
}

// Keep the previous straight segment on its own line. Intersect it with
// a standard heading through the new via instead of creating another bend.
fn slide(path: &mut [Point], original: &[Point], front: bool, limit: f64) -> bool {
    if path.len() < 3 {
        return false;
    }
    let last = path.len() - 1;
    let [end, corner, prev] = if front {
        [0, 1, 2]
    } else {
        [last, last - 1, last - 2]
    };
    let incoming = unit(sub(path[corner], path[prev]));
    let outgoing = nearest_axis(sub(original[end], original[corner]));
    let det = cross(incoming, outgoing);
    if det.abs() < EPS {
        return false;
    }
    let along = cross(sub(path[end], path[prev]), outgoing) / det;
    let next = add(path[prev], mul(incoming, along));
    if along <= EPS
        || dot(sub(path[end], next), outgoing) <= EPS
        || dist(next, path[corner]) > limit
        || close(next, path[corner])
    {
        return false;
    }
    path[corner] = next;
    true
}

fn tidy(t: &TraceInput, path: &[Point]) -> bool {
    if path.windows(2).any(|p| close(p[0], p[1])) || !keeps_pad_entries(t, &t.6, path) {
        return false;
    }
    let (turns, acute, aligned) = angles(path);
    let (old_turns, old_acute, old_aligned) = angles(&t.6);
    turns <= old_turns
        && acute <= old_acute
        && length(path) - aligned <= length(&t.6) - old_aligned + EPS
}

// All attached pieces move together. Endpoints of a pad, another via or
// a coincident trace without terminal metadata must never be dragged.
fn leads(
    via: Via,
    target: Point,
    traces: &[TraceInput],
    index: &HashMap<i64, usize>,
    preserves: &impl Fn(usize, usize, &[Point]) -> bool,
) -> Option<Vec<TraceEdit>> {
    let mut edits = via_proposal(via, target, traces)?;
    if edits.len()
        != traces
            .iter()
            .filter(|t| t.8.is_some_and(|(a, b)| a == via.0 || b == via.0))
            .count()
    {
        return None;
    }
    for (wire, path) in &mut edits {
        let i = index[wire];
        let t = &traces[i];
        let (a, b) = t.8?;
        let front = a == via.0;
        let end = if front { 0 } else { path.len() - 1 };
        if front == (b == via.0)
            || !close(path[end], target)
            || !close(path[path.len() - 1 - end], t.6[path.len() - 1 - end])
        {
            return None;
        }
        let mut straight = path.clone();
        let valid = |p: &[Point]| tidy(t, p) && preserves(i, t.1, p);
        if slide(&mut straight, &t.6, front, 2. * via.3)
            && valid(&straight)
            && (!valid(path) || bend_score(&straight, true) < bend_score(path, true))
        {
            *path = straight;
        } else if !valid(path) {
            // A straight pad lead has no corner to slide. Keep the original
            // heading to the pad and enter the via with a short 45 degree
            // approach, only for a real new passage (checked by the caller).
            if path.len() != 2 {
                return None;
            }
            let pad = path[1 - end];
            let heading = sub(t.6[end], pad);
            if !octilinear(heading) {
                return None;
            }
            let direction = unit(heading);
            let along = dot(sub(target, pad), direction);
            let side = cross(sub(target, pad), direction).abs();
            if side < t.3 / 2. || along - side <= EPS {
                return None;
            }
            path.insert(1, add(pad, mul(direction, along - side)));
            if !keeps_pad_entries(t, &t.6, path) || !preserves(i, t.1, path) {
                return None;
            }
        }
    }
    Some(edits)
}

fn removable(v: Via, vias: &[Via], traces: &[TraceInput], fixed: &[FixedCopper]) -> bool {
    if v.4 || via_edit(v, vias, traces) != Some(None) {
        return false;
    }
    // A pad, fixed copper or another barrel may rely on this one. Bounds
    // are intentionally conservative. Retain power/plane stitches too.
    if fixed
        .iter()
        .any(|(_, bounds)| box_gap(v.2, v.2, *bounds) <= v.3 + EPS)
        || vias
            .iter()
            .any(|p| p.0 != v.0 && dist(p.2, v.2) <= v.3 + p.3 + EPS)
    {
        return false;
    }
    // Even on one layer a barrel can join two disconnected ends. Only
    // allow touching traces if their copper already meets at the centre.
    traces.iter().filter(|t| t.2 == v.1).all(|t| {
        if t.5 {
            return false;
        }
        let d =
            t.6.windows(2)
                .map(|p| distance_segment(v.2, p[0], p[1]))
                .fold(f64::INFINITY, f64::min);
        d > v.3 + t.3 / 2. + EPS || (!t.4 && d + EPS < t.3 / 2.)
    })
}

struct Move {
    slot: usize,
    at: Point,
    edits: Vec<TraceEdit>,
    change: CorridorChange,
}

fn viable_target(window: &ViaWindow<'_>, target: Point, anchors: [usize; 4]) -> Option<usize> {
    let after = rows(window, target);
    if (0..4).any(|i| anchors[i] >= 2 && after[i] < anchors[i]) {
        return None;
    }
    Some(
        after.into_iter().filter(|n| *n >= 2).sum::<usize>()
            - anchors.into_iter().filter(|n| *n >= 2).sum::<usize>(),
    )
}

#[allow(clippy::too_many_arguments)]
pub(super) fn adjust(
    traces: &mut [TraceInput],
    vias: &mut Vec<Via>,
    fixed: &[FixedCopper],
    index: &HashMap<i64, usize>,
    clearance: f64,
    preserves: impl Fn(usize, usize, &[Point]) -> bool,
    ready: &Bound<'_, PyAny>,
    preview: &Bound<'_, PyAny>,
    commit: &Bound<'_, PyAny>,
) -> PyResult<(usize, usize, Vec<CorridorChange>)> {
    let mut order = Vec::new();
    let mut unused = Vec::new();
    for (slot, &v) in vias.iter().enumerate().filter(|(_, v)| !v.4) {
        if !ready.call0()?.is_truthy()? {
            break;
        }
        if let Some(w) = ViaWindow::around(v, traces, vias, fixed, clearance) {
            order.push((slot, w.traces.len() + w.neighbors.len(), w.room(v.2, &[])));
        } else if removable(v, vias, traces, fixed) {
            unused.push((v.0, None::<Point>));
        }
    }
    order.sort_by(|(a, d1, (p1, w1)), (b, d2, (p2, w2))| {
        p1.cmp(p2)
            .then(d2.cmp(d1))
            .then(w1.total_cmp(w2))
            .then(vias[*a].0.cmp(&vias[*b].0))
    });
    let mut plans = Vec::<Move>::new();
    let mut wires = HashSet::new();
    let mut attempts = 0;
    for (slot, _, old) in order {
        if !ready.call0()?.is_truthy()? {
            break;
        }
        let via = vias[slot];
        let Some(window) = ViaWindow::around(via, traces, vias, fixed, clearance) else {
            continue;
        };
        if plans
            .iter()
            .any(|p| window.neighbors.iter().any(|v| v.0 == p.change.0))
        {
            continue;
        }
        let anchors = rows(&window, via.2);
        let mut targets = row_targets(&window);
        for p in corridor_targets(&window, vias, traces) {
            if !targets.iter().any(|&q| close(p, q)) {
                targets.push(p);
            }
        }
        let mut choices = Vec::new();
        for target in targets {
            if !ready.call0()?.is_truthy()? {
                break;
            }
            attempts += 1;
            let Some(gain) = viable_target(&window, target, anchors) else {
                continue;
            };
            let Some(edits) = leads(via, target, traces, index, &preserves) else {
                continue;
            };
            if edits.iter().any(|e| wires.contains(&e.0)) {
                continue;
            }
            let room = window.room(target, &edits);
            if !worthwhile(old, room, gain) {
                continue;
            }
            let delta = edits
                .iter()
                .map(|e| length(&e.1) - length(&traces[index[&e.0]].6))
                .sum::<f64>();
            // A purely cosmetic alignment cannot increase the copper length.
            if room.0 == old.0 && room.1 <= old.1 + 0.01 && delta > EPS {
                continue;
            }
            let extra_turn = edits
                .iter()
                .any(|e| e.1.len() > traces[index[&e.0]].6.len());
            if extra_turn && (room.0 <= old.0 || delta > EPS) {
                continue;
            }
            let shift = dist(via.2, target);
            choices.push((extra_turn, gain, room, delta, shift, target, edits));
        }
        choices.sort_by(|(ea, ga, a, da, sa, ..), (eb, gb, b, db, sb, ..)| {
            ea.cmp(eb)
                .then(gb.cmp(ga))
                .then(b.0.cmp(&a.0))
                .then(b.1.total_cmp(&a.1))
                .then(da.total_cmp(db))
                .then(sa.total_cmp(sb))
        });
        for (_, _, room, _, _, target, edits) in choices {
            if !ready.call0()?.is_truthy()? {
                break;
            }
            let mut legal = true;
            for (wire, path) in &edits {
                if !preview
                    .call1((*wire, path, traces[index[wire]].3, true, false))?
                    .is_truthy()?
                {
                    legal = false;
                    break;
                }
            }
            if legal {
                wires.extend(edits.iter().map(|e| e.0));
                plans.push(Move {
                    slot,
                    at: target,
                    edits,
                    change: (via.0, window.layers.clone(), old.0, room.0, old.1, room.1),
                });
                break;
            }
        }
    }
    // Single global audit for the independent edits whenever possible.
    // On failure bisect only between vias, never inside a multi-layer move.
    let units: Vec<_> = (0..plans.len() + unused.len()).map(|i| vec![i]).collect();
    let saved = refine::salvage(&units, |batch| -> PyResult<_> {
        if !ready.call0()?.is_truthy()? {
            return Ok(None);
        }
        let mut lines = Vec::new();
        let mut shifts = Vec::new();
        for &i in batch.iter().flatten() {
            if let Some(p) = plans.get(i) {
                lines.extend(p.edits.iter());
                shifts.push((p.change.0, Some(p.at)));
            } else {
                shifts.push(unused[i - plans.len()]);
            }
        }
        Ok(Some(
            commit
                .call1((VIA_PHASE, lines, shifts, Vec::<WidthEdit>::new()))?
                .is_truthy()?,
        ))
    })?;
    let mut accepted = 0;
    let mut removed = HashSet::new();
    let mut corridors = Vec::new();
    for i in saved {
        accepted += 1;
        if let Some(p) = plans.get_mut(i) {
            accepted += p.edits.len();
            for (wire, path) in p.edits.drain(..) {
                traces[index[&wire]].6 = path;
            }
            vias[p.slot].2 = p.at;
            corridors.push(p.change.clone());
        } else {
            removed.insert(unused[i - plans.len()].0);
        }
    }
    vias.retain(|v| !removed.contains(&v.0));
    Ok((attempts + unused.len(), accepted, corridors))
}

fn worthwhile(old: Room, new: Room, gain: usize) -> bool {
    // Preserve existing channels. Permit a clean row even when no new
    // channel opens, provided the free width has not decreased.
    new.0 >= old.0 && (new.0 > old.0 || new.1 > old.1 + 0.01 || (gain > 0 && new.1 + EPS >= old.1))
}

#[cfg(test)]
mod tests {
    use super::*;
    fn trace(id: i64, layer: usize, points: Vec<Point>) -> TraceInput {
        (id, layer, 5, 0.2, false, false, points, (None, None), None)
    }

    #[test]
    fn rows_include_diagonals_and_preserve_existing_lines() {
        let via = (2, 5, (0.08, -0.08), 0.2, false);
        let mut t = trace(1, 0, vec![(-1., 0.), via.2]);
        t.8 = Some((1, 2));
        let mut u = t.clone();
        u.1 = 3;
        u.0 = 2;
        let traces = [t, u];
        let neighbors = [
            via,
            (3, 7, (1., 1.), 0.2, true),
            (4, 6, (-1., -1.), 0.2, true),
        ];
        let window = ViaWindow::around(via, &traces, &neighbors, &[], 0.1).unwrap();
        let target = row_targets(&window)[0];
        assert!(close(target, (0., 0.)));
        assert_eq!(
            viable_target(&window, target, rows(&window, via.2)),
            Some(2)
        );
        assert_eq!(viable_target(&window, via.2, rows(&window, target)), None);
        assert!(worthwhile((1, 0.3), (1, 0.3), 2));
        assert!(!worthwhile((1, 0.3), (1, 0.2), 2));
        assert!(!worthwhile((1, 0.3), (0, 0.4), 2));
    }

    #[test]
    fn one_heading_per_leg_and_gate_guard_for_all_incident_traces() {
        let via = (2, 5, (2., 1.), 0.2, false);
        let mut t = trace(0, 0, vec![(0., 0.), (1., 0.), via.2]);
        t.8 = Some((1, 2));
        let mut u = trace(1, 5, vec![via.2, (1., 0.), (0., 0.)]);
        u.8 = Some((2, 3));
        let mut traces = [t, u];
        let idx = HashMap::from([(0i64, 0usize), (1, 1)]);
        let at = (1.9, 1.);
        let edits = leads(via, at, &traces, &idx, &|_, _, _| true).unwrap();
        assert_eq!(edits.len(), 2);
        for (_, path) in edits {
            assert!(close(path[1], (0.9, 0.)));
            assert!(path.windows(2).all(|p| octilinear(sub(p[1], p[0]))));
        }
        assert!(leads(via, at, &traces, &idx, &|_, layer, _| layer == 0).is_none());
        traces[1].4 = true;
        assert!(leads(via, at, &traces, &idx, &|_, _, _| true).is_none());
    }

    #[test]
    fn never_remove_fixed_vias_bridges_or_plane_stitches() {
        let v = (1, 5, (0., 0.), 0.2, false);
        let t = trace(0, 0, vec![(-1., 0.), (1., 0.)]);
        assert!(removable(v, &[v], std::slice::from_ref(&t), &[]));
        let mut anchor = v;
        anchor.4 = true;
        assert!(!removable(anchor, &[anchor], &[], &[]));
        let mut u = t.clone();
        u.1 = 5;
        assert!(!removable(v, &[v], &[t.clone(), u], &[]));
        let fixed = [(vec![4], [-1., -1., 0.2, 0.2])];
        assert!(!removable(v, &[v], &[], &fixed));
        let mut power = t.clone();
        power.5 = true;
        assert!(!removable(v, &[v], &[power], &[]));
        let mut same_layer = t;
        same_layer.8 = Some((1, 2));
        assert!(!removable(v, &[v], &[same_layer], &[]));
        let partial = trace(1, 0, vec![(-1., 0.), (-0.15, 0.)]);
        assert!(!removable(v, &[v], &[partial], &[]));
    }
}
