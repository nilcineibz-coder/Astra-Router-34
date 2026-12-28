//! Parallel runs restricted to the interval in which their neighbours actually coexist.
use super::*;

const REACH: f64 = 2.5;

fn extent(leg: Leg, axis: Point) -> (f64, f64) {
    let (a, b) = (dot(leg.a, axis), dot(leg.b, axis));
    (a.min(b), a.max(b))
}

fn at(leg: Leg, axis: Point, position: f64) -> Point {
    let tangent = sub(leg.b, leg.a);
    add(
        leg.a,
        mul(tangent, (position - dot(leg.a, axis)) / dot(tangent, axis)),
    )
}

fn clip(mut leg: Leg, axis: Point, lo: f64, hi: f64) -> Leg {
    let (a, b) = (at(leg, axis, lo), at(leg, axis, hi));
    (leg.a, leg.b) = if dot(sub(leg.b, leg.a), axis) < 0. {
        (b, a)
    } else {
        (a, b)
    };
    leg.span = dist(a, b);
    leg
}

// Move the two existing corners along the entering and exiting rays. This
// leaves a straight approach to a pad intact, including for rotated pads.
// An almost tangent ray belongs to a smooth arc, not a corner we may slide.
pub(super) fn slide(
    trace: &TraceInput,
    path: &[Point],
    leg: Leg,
    axis: Point,
    offset: f64,
) -> Option<Vec<Point>> {
    let i = leg.segment;
    if i == 0 || i + 2 >= path.len() {
        return None;
    }
    let origin = add(mul(add(leg.a, leg.b), 0.5), mul(normal(axis), offset));
    let intersection = |base, corner| {
        let d = sub(corner, base);
        let denominator = cross(d, axis);
        if denominator.abs() <= 0.25 * norm(d) {
            return None;
        }
        let ratio = cross(sub(origin, base), axis) / denominator;
        // A slide must not fold the approaches back or collapse a short lead.
        (ratio >= 0.5 && ratio <= 1.5).then(|| add(base, mul(d, ratio)))
    };
    let a = intersection(path[i - 1], path[i])?;
    let b = intersection(path[i + 2], path[i + 1])?;
    if dist(a, path[i]).max(dist(b, path[i + 1])) < 0.01
        || dot(sub(b, a), unit(sub(path[i + 1], path[i]))) < dist(path[i], path[i + 1]) * 0.6
    {
        return None;
    }
    let mut out = path.to_vec();
    out[i] = a;
    out[i + 1] = b;
    let (bends, acute, _) = angles(path);
    let (turns, sharp, _) = angles(&out);
    (turns <= bends && sharp <= acute && keeps_pad_entries(trace, path, &out)).then_some(out)
}

// A sampled fillet meets the straight run almost tangentially. Sliding just
// its last point would create a kink. Translate the complete turn along its
// other tangent, allowing the straight sections to absorb the difference.
fn slide_arcs(t: &TraceInput, path: &[Point], leg: Leg, offset: f64) -> Option<Vec<Point>> {
    let i = leg.segment;
    let side = normal(leg.axis);
    let tangent = |start: usize, step: isize| -> Option<(usize, Point)> {
        let mut at = start;
        let mut prior = sub(path[start], path[start.checked_add_signed(-step)?]);
        let mut turn = 0.;
        let mut total = 0.;
        for _ in 0..=32 {
            let next = at.checked_add_signed(step)?;
            let v = sub(*path.get(next)?, path[at]);
            let span = norm(v);
            let theta = cross(prior, v).atan2(dot(prior, v));
            if span < EPS || theta.abs() > 25f64.to_radians() {
                return None;
            }
            if theta.abs() > 1f64.to_radians() {
                if turn * theta < 0. {
                    return None;
                }
                turn += theta;
            }
            let lateral = dot(side, v);
            if span > t.3.max(0.15) && lateral.abs() > span * 0.25 && at != start {
                let ratio = offset / lateral;
                if ratio.abs() > 0.5 {
                    return None;
                }
                return Some((at, mul(v, ratio)));
            }
            total += span;
            if total > 2. * t.3.max(0.75) || turn.abs() > std::f64::consts::FRAC_PI_2 + EPS {
                return None;
            }
            prior = v;
            at = next;
        }
        None
    };
    let (left, a) = tangent(i, -1)?;
    let (right, b) = tangent(i + 1, 1)?;
    let mut out = path.to_vec();
    for p in &mut out[left..=i] {
        *p = add(*p, a);
    }
    for p in &mut out[i + 1..=right] {
        *p = add(*p, b);
    }
    if dot(sub(out[i + 1], out[i]), unit(sub(leg.b, leg.a))) < 0.6 * leg.span {
        return None;
    }
    let old = angles(path);
    let new = angles(&out);
    (new.0 <= old.0 && new.1 <= old.1 && keeps_pad_entries(t, path, &out)).then_some(out)
}

// Equalize actual copper gaps, accounting for the width of each member.
// Measure at a common section, not at the first vertex of the neighbour
// (which can be at the *other* end of an almost parallel trace).
fn uniform_lane(
    traces: &[TraceInput],
    leg: Leg,
    peers: &[Leg],
    clearance: f64,
) -> Option<(Point, f64)> {
    let centre = mul(add(leg.a, leg.b), 0.5);
    let anchor = peers
        .iter()
        .copied()
        .chain([leg])
        .min_by_key(|p| (!traces[p.trace].4, !octilinear(p.axis), traces[p.trace].0))?;
    let mut axis = anchor.axis;
    if dot(axis, leg.axis) < 0. {
        axis = mul(axis, -1.);
    }
    let square = nearest_axis(axis);
    // Snap to an exact grid direction only if it agrees with the guide.
    if !traces[anchor.trace].4 && cross(square, axis).abs() <= 0.035 {
        axis = square;
    }
    if octilinear(leg.axis) && !octilinear(axis) {
        return None;
    }
    let mut group = vec![(0., leg.trace)];
    for &p in peers {
        let separation = dot(sub(mul(add(p.a, p.b), 0.5), centre), normal(axis));
        group.push((separation, p.trace));
    }
    group.sort_by(|a, b| a.0.total_cmp(&b.0));
    let rank = group.iter().position(|p| p.1 == leg.trace)?;
    let occupied = |pair: &[(f64, usize)]| (traces[pair[0].1].3 + traces[pair[1].1].3) * 0.5;
    let gap = (group.last()?.0 - group[0].0 - group.windows(2).map(occupied).sum::<f64>())
        / peers.len() as f64;
    if gap < clearance - EPS {
        return None;
    }
    let offset = group[0].0
        + group[..=rank]
            .windows(2)
            .map(|p| gap + occupied(p))
            .sum::<f64>();
    Some((axis, offset))
}

pub(super) fn covers(points: &[Point], lane: (Point, Point)) -> bool {
    let (a, b) = lane;
    points
        .windows(2)
        .any(|p| distance_segment(a, p[0], p[1]) <= EPS && distance_segment(b, p[0], p[1]) <= EPS)
}

// Use a neighbour's existing circular bend as a guide only over the common
// run. The pads and the unrelated portions at either end remain anchored.
fn guided_bend(
    traces: &[TraceInput],
    pair: [Leg; 2],
    guide: [Leg; 2],
    clearance: f64,
) -> Option<Vec<Point>> {
    let [entry, exit] = pair;
    let [first, last] = guide;
    if first.trace != last.trace || first.segment.abs_diff(last.segment) > 24 {
        return None;
    }
    let forward = first.segment < last.segment;
    let shared_middle = |leg: Leg, peer: Leg| {
        let (a, b) = extent(leg, leg.axis);
        let (c, d) = extent(peer, leg.axis);
        let position = (a.max(c) + b.min(d)) / 2.;
        (at(leg, leg.axis, position), at(peer, leg.axis, position))
    };
    let (a, mid_a) = shared_middle(entry, first);
    let (b, mid_b) = shared_middle(exit, last);
    let guide = &traces[first.trace].6;
    let mut section = vec![mid_a];
    if forward {
        section.extend_from_slice(&guide[first.segment + 1..=last.segment]);
    } else if first.segment != last.segment {
        section.extend(
            guide[last.segment + 1..=first.segment]
                .iter()
                .rev()
                .copied(),
        );
    }
    section.push(mid_b);
    if section.len() < 5 || angles(&section).0 != 1 {
        return None;
    }
    let incoming = unit(sub(section[1], mid_a));
    let outgoing = unit(sub(mid_b, section[section.len() - 2]));
    if dot(incoming, unit(sub(entry.b, entry.a))) < 0.99
        || dot(outgoing, unit(sub(exit.b, exit.a))) < 0.99
    {
        return None;
    }
    let left = dot(sub(a, mid_a), normal(incoming));
    let right = dot(sub(b, mid_b), normal(outgoing));
    let offset = (left + right) / 2.;
    let minimum = clearance + (traces[first.trace].3 + traces[entry.trace].3) / 2.;
    if left * right <= 0. || offset.abs() < minimum {
        return None;
    }
    let mut lane = offset_curve(&section, offset);
    // Connect small differences of spacing with diagonal transitions.
    lane[0] = add(lane[0], mul(incoming, (left - offset).abs()));
    let n = lane.len() - 1;
    lane[n] = sub(lane[n], mul(outgoing, (right - offset).abs()));
    let path = &traces[entry.trace].6;
    let mut trial = path[..=entry.segment].to_vec();
    trial.push(a);
    trial.extend(lane);
    trial.push(b);
    trial.extend_from_slice(&path[exit.segment + 1..]);
    trial.dedup_by(|p, q| close(*p, *q));
    Some(trial)
}

pub(super) struct Corridors {
    legs: Vec<Leg>,
    neighbours: Vec<Vec<usize>>,
    by_trace: Vec<Vec<usize>>,
}

impl Corridors {
    // The corridor index contains every long run. Keep the preview budget
    // per wire bounded even when a serpentine crosses many passages.
    pub(super) fn breathing<E>(
        &self,
        traces: &[TraceInput],
        trace: usize,
        clearance: f64,
        breathing: f64,
        mut probe: impl FnMut(&[Point]) -> Result<bool, E>,
    ) -> Result<Vec<Vec<Point>>, E> {
        let t = &traces[trace];
        let mut runs = Vec::new();
        for &i in &self.by_trace[trace] {
            let leg = self.legs[i];
            if leg.segment == 0 || leg.segment + 2 >= t.6.len() {
                continue;
            }
            let side = normal(leg.axis);
            let mut span = 0.;
            let mut moment = 0.;
            self.visit(i, |part, peers| {
                let centre = mul(add(part.a, part.b), 0.5);
                let mut upper = f64::INFINITY;
                let mut lower = f64::NEG_INFINITY;
                for &peer in peers {
                    let n = &traces[peer.trace];
                    let d = dot(sub(mul(add(peer.a, peer.b), 0.5), centre), side);
                    let limit = clearance + (t.3 + n.3) * 0.5;
                    if d > 0. {
                        upper = upper.min(d - limit);
                    } else {
                        lower = lower.max(d + limit);
                    }
                }
                if upper.is_finite() && lower.is_finite() && lower < upper {
                    moment += part.span * (lower + upper) * 0.5;
                    span += part.span;
                }
            });
            let target = (span > EPS).then(|| moment / span);
            let cap = (clearance * breathing).min(leg.span / 4.);
            if cap <= EPS || target.is_some_and(|v| v.abs() <= 0.015) {
                continue;
            }
            // Long shared intervals with visibly unbalanced gaps go first.
            runs.push((moment.abs(), leg, cap, target));
        }
        runs.sort_by(|a, b| b.0.total_cmp(&a.0).then(b.1.span.total_cmp(&a.1.span)));
        let mut selected = Vec::<usize>::new();
        let mut current = t.6.clone();
        let mut budget = 12;
        for (_, leg, cap, target) in runs.into_iter().take(4) {
            if budget == 0 {
                break;
            }
            if selected.iter().any(|&s| s.abs_diff(leg.segment) < 2) {
                continue;
            }
            let mut try_at = |offset: f64| -> Result<Option<Vec<Point>>, E> {
                if budget == 0 {
                    return Ok(None);
                }
                let Some(path) = slide(t, &current, leg, leg.axis, offset)
                    .or_else(|| slide_arcs(t, &current, leg, offset))
                else {
                    return Ok(None);
                };
                budget -= 1;
                Ok(probe(&path)?.then_some(path))
            };
            let offset = if let Some(mid) = target {
                mid.clamp(-cap, cap)
            } else {
                // A one-sided passage can have a pad, via or board edge on
                // the other side. Ask the live checker about both directions.
                let mut limits = [0., 0.];
                for (k, sign) in [-1., 1.].into_iter().enumerate() {
                    for fraction in [1., 0.5, 0.25] {
                        let shift = sign * cap * fraction;
                        if try_at(shift)?.is_some() {
                            limits[k] = shift;
                            break;
                        }
                    }
                }
                (limits[0] + limits[1]) * 0.5
            };
            for trial in [offset, offset * 0.5, offset * 0.25] {
                if trial.abs() <= 0.015 {
                    break;
                }
                if let Some(path) = try_at(trial)? {
                    selected.push(leg.segment);
                    current = path;
                    break;
                }
            }
        }
        Ok(if selected.is_empty() {
            vec![]
        } else {
            vec![current]
        })
    }

    pub(super) fn components(&self) -> Vec<usize> {
        let mut labels = vec![usize::MAX; self.by_trace.len()];
        for start in 0..labels.len() {
            if labels[start] != usize::MAX {
                continue;
            }
            let mut stack = vec![start];
            labels[start] = start;
            while let Some(wire) = stack.pop() {
                for &leg in &self.by_trace[wire] {
                    for &peer in &self.neighbours[leg] {
                        let next = self.legs[peer].trace;
                        if labels[next] == usize::MAX {
                            labels[next] = start;
                            stack.push(next);
                        }
                    }
                }
            }
        }
        labels
    }

    pub(super) fn new(traces: &[TraceInput]) -> Self {
        let legs: Vec<_> = traces
            .iter()
            .enumerate()
            .flat_map(|(i, t)| trace_legs(i, t))
            .collect();
        let mut by_trace = vec![Vec::new(); traces.len()];
        let mut neighbours = vec![Vec::new(); legs.len()];
        let mut sweep: Vec<_> = (0..legs.len()).collect();
        let layer = |i: usize| traces[legs[i].trace].1;
        sweep.sort_by(|&a, &b| {
            layer(a).cmp(&layer(b)).then_with(|| {
                legs[a]
                    .a
                    .0
                    .min(legs[a].b.0)
                    .total_cmp(&legs[b].a.0.min(legs[b].b.0))
            })
        });
        for (pos, &i) in sweep.iter().enumerate() {
            let a = legs[i];
            by_trace[a.trace].push(i);
            for &j in &sweep[pos + 1..] {
                let b = legs[j];
                if layer(i) != layer(j) || b.a.0.min(b.b.0) > a.a.0.max(a.b.0) + REACH {
                    break;
                }
                if a.trace == b.trace
                    || cross(a.axis, b.axis).abs() > 0.035
                    || a.a.1.min(a.b.1) > b.a.1.max(b.b.1) + REACH
                    || b.a.1.min(b.b.1) > a.a.1.max(a.b.1) + REACH
                {
                    continue;
                }
                let (x, y) = extent(a, a.axis);
                let (u, v) = extent(b, a.axis);
                let (lo, hi) = (x.max(u), y.min(v));
                if hi - lo < 0.55 * a.span.min(b.span) {
                    continue;
                }
                let separation = |s| dot(sub(at(b, a.axis, s), at(a, a.axis, s)), normal(a.axis));
                let (left, right) = (separation(lo), separation(hi));
                if left * right <= 0. || left.abs().max(right.abs()) > REACH {
                    continue;
                }
                neighbours[i].push(j);
                neighbours[j].push(i);
            }
        }
        Self {
            legs,
            neighbours,
            by_trace,
        }
    }

    // Split at peer endpoints. A turn in another trace can produce two
    // neighbouring legs but contributes just one lane at a given cross-section.
    fn visit(&self, i: usize, mut visit: impl FnMut(Leg, &[Leg])) {
        let leg = self.legs[i];
        let (start, end) = extent(leg, leg.axis);
        let intervals: Vec<_> = self.neighbours[i]
            .iter()
            .map(|&j| {
                let peer = self.legs[j];
                let (x, y) = extent(peer, leg.axis);
                (x.max(start), y.min(end), peer)
            })
            .collect();
        let mut cuts: Vec<_> = intervals
            .iter()
            .flat_map(|(lo, hi, _)| [*lo, *hi])
            .collect();
        cuts.sort_by(f64::total_cmp);
        cuts.dedup_by(|a, b| (*a - *b).abs() <= EPS);
        for interval in cuts.windows(2) {
            let (lo, hi) = (interval[0], interval[1]);
            let mid = (lo + hi) / 2.;
            let current = clip(leg, leg.axis, lo, hi);
            let mut group: Vec<_> = intervals
                .iter()
                .filter(|(x, y, _)| *x < mid && mid < *y)
                .map(|&(_, _, peer)| clip(peer, leg.axis, lo, hi))
                .collect();
            group.sort_by(|a, b| {
                a.trace.cmp(&b.trace).then_with(|| {
                    let d = |p: &Leg| dist(at(*p, leg.axis, mid), at(leg, leg.axis, mid));
                    d(a).total_cmp(&d(b))
                })
            });
            group.dedup_by_key(|p| p.trace);
            if !group.is_empty() {
                visit(current, &group);
            }
        }
    }

    pub(super) fn choices(
        &self,
        traces: &[TraceInput],
        trace: usize,
        clearance: f64,
    ) -> Vec<Vec<Point>> {
        let path = &traces[trace].6;
        let mut ordered = self.by_trace[trace].clone();
        ordered.sort_by_key(|&i| self.legs[i].segment);
        let mut guided = Vec::new();
        for pair in ordered.windows(2) {
            let (i, k) = (pair[0], pair[1]);
            if self.legs[k].segment - self.legs[i].segment > 24 {
                continue;
            }
            for &j in &self.neighbours[i] {
                let peer = self.legs[j].trace;
                // Fixed guides and the lower wire ID are stable under reversed iteration.
                if !traces[peer].4 && traces[peer].0 >= traces[trace].0 {
                    continue;
                }
                for &l in &self.neighbours[k] {
                    if self.legs[l].trace != peer {
                        continue;
                    }
                    if let Some(curve) = guided_bend(
                        traces,
                        [self.legs[i], self.legs[k]],
                        [self.legs[j], self.legs[l]],
                        clearance,
                    ) {
                        guided.push(curve);
                    }
                }
            }
        }
        let mut runs = Vec::new();
        let mut slides = Vec::new();
        let mut partial = false;
        for &i in &self.by_trace[trace] {
            self.visit(i, |leg, peers| {
                if leg.span < 1.2 {
                    return;
                }
                let quality = leg.span * peers.len() as f64;
                let full = leg.span > 0.85 * self.legs[i].span;
                if full {
                    // Give a corner-preserving move priority over an
                    // additional diagonal ramp at each end of the lane.
                    if let Some((dir, offset)) = uniform_lane(traces, leg, peers, clearance) {
                        if let Some(moved) = slide(&traces[trace], path, leg, dir, offset) {
                            slides.push((quality, leg.segment, moved));
                            return;
                        }
                    }
                } else {
                    partial = true;
                }
                if let Some(aligned) = bus(traces, leg, peers, clearance) {
                    // A concentric guide may span the full wire only when its
                    // anchor and both of the wire's endpoints also coincide.
                    if close(leg.a, path[leg.segment]) && close(leg.b, path[leg.segment + 1]) {
                        if let Some(curve) = shared_curve(traces, leg, peers, &aligned, clearance) {
                            runs.push((quality, leg.segment, curve, false));
                        }
                    }
                    // A straight, anchored connection is already optimal.
                    // A ramp is useful on a partial run between distinct
                    // approaches, but not for a tiny full-length correction.
                    if path.len() > 2 && (!full || angles(&aligned).0 <= angles(path).0) {
                        runs.push((quality, leg.segment, aligned, true));
                    }
                }
            });
        }
        runs.sort_by(|a, b| b.0.total_cmp(&a.0));
        // Joint trial for multiple passages of one wire. Splice at most one
        // edit per original segment, so the original indices remain valid.
        let mut edits = vec![None; path.len() - 1];
        for (_, segment, candidate, local) in &runs {
            if *local && edits[*segment].is_none() {
                let end = candidate.len() - (path.len() - segment - 1);
                edits[*segment] = Some(&candidate[segment + 1..end]);
            }
        }
        let mut choices = guided;
        slides.sort_by(|a, b| b.0.total_cmp(&a.0));
        let mut combined = path.clone();
        let mut used = Vec::<usize>::new();
        for (_, segment, candidate) in &slides {
            if used.iter().any(|&s| s.abs_diff(*segment) < 2) {
                continue;
            }
            used.push(*segment);
            combined[*segment] = candidate[*segment];
            combined[*segment + 1] = candidate[*segment + 1];
        }
        if used.len() > 1 && angles(&combined).0 <= angles(path).0 {
            choices.push(combined);
        }
        choices.extend(slides.into_iter().map(|(_, _, path)| path));
        if partial && edits.iter().flatten().count() > 1 {
            let mut joint = vec![path[0]];
            for (i, points) in edits.into_iter().enumerate() {
                if let Some(points) = points {
                    joint.extend_from_slice(points);
                }
                joint.push(path[i + 1]);
            }
            if angles(&joint).0 <= angles(path).0 {
                choices.push(joint);
            }
        }
        choices.extend(runs.into_iter().map(|(_, _, path, _)| path));
        choices
    }

    pub(super) fn spacing(&self, traces: &[TraceInput]) -> (Option<f64>, f64) {
        let (mut weight, mut sum, mut square) = (0., 0., 0.);
        for (i, leg) in self.legs.iter().enumerate() {
            self.visit(i, |part, peers| {
                let side = normal(leg.axis);
                let midgap = |p: Leg| {
                    dot(
                        sub(mul(add(p.a, p.b), 0.5), mul(add(part.a, part.b), 0.5)),
                        side,
                    )
                };
                for sign in [-1., 1.] {
                    let Some(peer) = peers
                        .iter()
                        .filter(|p| sign * midgap(**p) > 0.)
                        .min_by(|a, b| midgap(**a).abs().total_cmp(&midgap(**b).abs()))
                    else {
                        continue;
                    };
                    if leg.trace >= peer.trace || traces[leg.trace].2 == traces[peer.trace].2 {
                        continue;
                    }
                    let radii = 0.5 * (traces[leg.trace].3 + traces[peer.trace].3);
                    let gap_at =
                        |p| sign * dot(sub(at(*peer, leg.axis, dot(p, leg.axis)), p), side) - radii;
                    let (a, b) = (gap_at(part.a), gap_at(part.b));
                    weight += part.span;
                    sum += part.span * (a + b) / 2.;
                    square += part.span * (a * a + a * b + b * b) / 3.;
                }
            });
        }
        (
            (weight > 0.).then(|| (square / weight - (sum / weight).powi(2)).max(0.).sqrt()),
            weight,
        )
    }

    pub(super) fn new_lanes(&self, trace: usize, original: &[Point]) -> Vec<(Point, Point)> {
        let mut lanes = Vec::new();
        for &i in &self.by_trace[trace] {
            self.visit(i, |part, _| {
                if part.span >= 1.2 && !covers(original, (part.a, part.b)) {
                    lanes.push((part.a, part.b));
                }
            });
        }
        lanes
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn trace(id: i64, width: f64, points: &[Point]) -> TraceInput {
        (
            id,
            0,
            id,
            width,
            false,
            false,
            points.to_vec(),
            (None, None),
            None,
        )
    }

    #[test]
    fn entire_fillets_move_on_their_tangents_without_new_bends() {
        let p = [(0., 0.), (3., 3.), (11., 3.), (14., 6.)];
        let mut path = arc_corner(p[0], p[1], p[2]);
        path.pop();
        path.extend_from_slice(&arc_corner(p[1], p[2], p[3])[1..]);
        let t = trace(1, 0.2, &path);
        let leg = trace_legs(0, &t)
            .max_by(|a, b| a.span.total_cmp(&b.span))
            .unwrap();
        let moved = slide_arcs(&t, &path, leg, 0.2).unwrap();
        assert_eq!(angles(&moved).0, 2);
        assert!((moved[leg.segment].1 - 3.2).abs() < EPS);
        assert_eq!((moved[0], moved.last()), (path[0], path.last()));
        for i in 1..leg.segment {
            assert!((dist(moved[i], moved[i + 1]) - dist(path[i], path[i + 1])).abs() < EPS);
        }
    }

    #[test]
    fn bus_uses_existing_corner_rays_and_equalizes_copper_edges() {
        let traces = [
            trace(1, 0.2, &[(8., 0.), (2., 0.)]),
            trace(2, 0.2, &[(0., -1.3), (2., 0.7), (8., 0.76), (10., 2.76)]),
            trace(3, 0.6, &[(2., 2.), (8., 2.)]),
        ];
        let index = Corridors::new(&traces);
        let choices = index.choices(&traces, 1, 0.2);
        let path = &choices[0];
        assert_eq!(path.len(), 4);
        assert!((path[1].1 - 0.9).abs() < EPS && (path[2].1 - 0.9).abs() < EPS);
        assert!(path.windows(2).all(|p| octilinear(sub(p[1], p[0]))));
        assert_eq!((path[0], path[3]), (traces[1].6[0], traces[1].6[3]));
    }

    #[test]
    fn breathing_fixes_two_separate_passages_in_one_wire_without_extra_bends() {
        let traces = [
            trace(0, 0.2, &[(2., 0.), (8., 0.)]),
            trace(
                1,
                0.2,
                &[
                    (0., -1.2),
                    (2., 0.8),
                    (8., 0.8),
                    (10., 2.8),
                    (16., 2.8),
                    (18., 4.8),
                ],
            ),
            trace(2, 0.2, &[(2., 2.), (8., 2.)]),
            trace(3, 0.2, &[(10., 2.), (16., 2.)]),
            trace(4, 0.2, &[(10., 4.), (16., 4.)]),
        ];
        let index = Corridors::new(&traces);
        let mut calls = 0;
        let choices = index
            .breathing(&traces, 1, 0.2, 1.5, |_| {
                calls += 1;
                Ok::<_, ()>(true)
            })
            .unwrap();
        assert!(calls <= 12);
        let path = &choices[0];
        assert!(close(path[1], (2.2, 1.)) && close(path[4], (16.2, 3.)));
        assert_eq!(angles(path).0, angles(&traces[1].6).0);
        assert!(path.windows(2).all(|p| octilinear(sub(p[1], p[0]))));
        assert!(index
            .breathing(&traces, 1, 0.2, 1.5, |_| Ok::<_, ()>(false))
            .unwrap()
            .is_empty());
    }

    #[test]
    fn breathing_accepts_only_a_feasible_fraction_and_keeps_straight_pads() {
        let traces = [
            trace(0, 0.2, &[(2., 0.), (8., 0.)]),
            trace(1, 0.2, &[(0., -1.4), (2., 0.6), (8., 0.6), (10., 2.6)]),
            trace(2, 0.2, &[(2., 2.), (8., 2.)]),
        ];
        let index = Corridors::new(&traces);
        let choices = index
            .breathing(&traces, 1, 0.2, 2., |p| Ok::<_, ()>(p[1].1 < 0.85))
            .unwrap();
        assert!((choices[0][1].1 - 0.8).abs() < EPS);
        assert!(index
            .breathing::<()>(&traces, 0, 0.2, 2., |_| panic!(
                "no room to slide a straight pad-to-pad line"
            ))
            .unwrap()
            .is_empty());
    }
}
