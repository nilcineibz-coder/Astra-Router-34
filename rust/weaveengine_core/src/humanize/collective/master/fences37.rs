//! Local, bounded adaptation of direction-constrained routing. Only monotone
//! spans are eligible: this is not a global minimum-link or homotopy solver.
use super::*;

struct Lane {
    trace: usize,
    first: usize,
    last: usize,
    reverse: bool,
    // Longitudinal x strictly increases, even for traces routed backwards.
    old: Vec<Point>,
    center: f64,
    half: f64,
}

fn project(p: Point, u: Point) -> Point {
    (dot(p, u), dot(p, normal(u)))
}
fn world(p: Point, u: Point) -> Point {
    add(mul(u, p.0), mul(normal(u), p.1))
}

fn lane(t: &TraceInput, l: Leg, u: Point) -> Lane {
    let reverse = dot(sub(l.b, l.a), u) < 0.;
    let forward = if reverse { mul(u, -1.) } else { u };
    // Stop at a turn back, a cross street or a long series of bends.
    let advances = |i| dot(unit(sub(t.6[i + 1], t.6[i])), forward) >= 0.65;
    let (mut first, mut last) = (l.segment, l.segment + 1);
    while first > 0 && first + 3 > l.segment && advances(first - 1) {
        first -= 1;
    }
    while last + 1 < t.6.len() && last < l.segment + 4 && advances(last) {
        last += 1;
    }
    let mut old: Vec<_> = t.6[first..=last].iter().map(|&p| project(p, u)).collect();
    if reverse {
        old.reverse();
    }
    Lane {
        trace: l.trace,
        first,
        last,
        reverse,
        old,
        center: dot(middle(l), normal(u)),
        half: t.3 * 0.5,
    }
}

fn at(p: &[Point], x: f64) -> Option<f64> {
    let i = p.partition_point(|a| a.0 < x).max(1);
    let a = p[i - 1];
    if x < a.0 {
        return None;
    }
    let b = *p.get(i)?;
    Some(a.1 + (x - a.0) * (b.1 - a.1) / (b.0 - a.0))
}

// The difference of two piecewise-linear graphs is affine between any two
// consecutive knots of their union. Checking all knots covers both joins.
fn ordered(a: &[Point], b: &[Point], sep: f64) -> bool {
    a.iter().chain(b).all(|&(x, _)| match (at(a, x), at(b, x)) {
        (Some(lo), Some(hi)) => hi - lo + EPS >= sep,
        _ => true,
    })
}

// Clip each admissible interval by all preceding and following wires.
// sep[i] is the required centre distance between lanes i and i+1.
fn propagate(bounds: &mut [(f64, f64)], sep: &[f64]) -> bool {
    for i in 1..bounds.len() {
        bounds[i].0 = bounds[i].0.max(bounds[i - 1].0 + sep[i - 1]);
    }
    for i in (0..sep.len()).rev() {
        bounds[i].1 = bounds[i].1.min(bounds[i + 1].1 - sep[i]);
    }
    bounds.iter().all(|&(lo, hi)| lo <= hi)
}

fn heights(row: &[Lane], section: Point, walls: Point, gap: f64, blend: f64) -> Option<Vec<f64>> {
    let mut bounds = Vec::new();
    for r in row {
        let (a, b) = (r.old[0], *r.old.last()?);
        // A diagonal at 45 degrees consumes |delta y| of longitudinal room.
        let (left, right) = (section.0 - a.0, b.0 - section.1);
        bounds.push((
            (walls.0 + gap + r.half)
                .max(a.1 - left)
                .max(b.1 - right)
                .max(r.center - 0.9),
            (walls.1 - gap - r.half)
                .min(a.1 + left)
                .min(b.1 + right)
                .min(r.center + 0.9),
        ));
    }
    let sep: Vec<_> = row
        .windows(2)
        .map(|w| w[0].half + w[1].half + gap)
        .collect();
    if !propagate(&mut bounds, &sep) {
        return None;
    }
    let span = row.last()?.center - row.first()?.center;
    let width = sep.iter().sum::<f64>();
    let extra = ((span - width) / sep.len().max(1) as f64).clamp(0., 0.35);
    let mut axis = row[0].center + (span - width - extra * sep.len() as f64) * 0.5;
    let mut result: Vec<f64> = Vec::new();
    for (i, r) in row.iter().enumerate() {
        let (mut lo, hi) = bounds[i];
        if i > 0 {
            axis += sep[i - 1] + extra;
            lo = lo.max(result[i - 1] + sep[i - 1]);
        }
        if lo > hi + EPS {
            return None;
        }
        result.push((r.center + (axis - r.center) * blend).clamp(lo.min(hi), hi));
    }
    Some(result)
}

fn straighten(r: &Lane, y: f64) -> Vec<Point> {
    let (a, b) = (r.old[0], *r.old.last().unwrap());
    clean(&[a, (a.0 + (a.1 - y).abs(), y), (b.0 - (b.1 - y).abs(), y), b])
}

fn preserve_side(old: &[Point], new: &[Point], p: Point) -> bool {
    match (at(old, p.0), at(new, p.0)) {
        (Some(a), Some(b)) => (a - p.1).signum() == (b - p.1).signum() || (a - b).abs() <= EPS,
        _ => true,
    }
}

// Splice inside two exact anchors. Do not clean the original outer segments
// (they can include pad approaches or small arcs outside the window).
fn splice(
    t: &TraceInput,
    r: &Lane,
    local: &[Point],
    u: Point,
    gates: &Gates,
    q: f64,
) -> Option<Vec<Point>> {
    let mut piece: Vec<_> = local.iter().map(|&p| world(p, u)).collect();
    if r.reverse {
        piece.reverse();
    }
    piece[0] = t.6[r.first];
    *piece.last_mut()? = t.6[r.last];
    if !piece.windows(2).all(|w| octilinear(sub(w[1], w[0]))) {
        return None;
    }
    let mut p = t.6[..r.first].to_vec();
    p.extend_from_slice(&piece);
    let end = p.len();
    p.extend_from_slice(&t.6[r.last + 1..]);
    for w in p[r.first.saturating_sub(1)..(end + 1).min(p.len())].windows(3) {
        if dot(unit(sub(w[1], w[0])), unit(sub(w[2], w[1]))) + EPS < std::f64::consts::FRAC_1_SQRT_2
        {
            return None;
        }
    }
    if !safe(t, &p)
        || p.len() > t.6.len()
        || length(&p) > length(&t.6) + EPS
        || gates.crossings(&t.6, q) != gates.crossings(&p, q)
    {
        return None;
    }
    Some(p)
}

// A neighbour may serve as a fixed guide if changing its bends would lose
// a gate. The entire bundle, including those guides, must still be ordered.
fn proposal(
    ts: &[TraceInput],
    row: &[Lane],
    ys: &[f64],
    u: Point,
    gap: f64,
    fixed: &[FixedCopper],
    vs: &[Via],
    gates: &Gates,
    q: f64,
) -> Option<Group> {
    let mut group = Group::default();
    let mut chosen: Vec<Vec<Point>> = Vec::new();
    for (i, r) in row.iter().enumerate() {
        let t = &ts[r.trace];
        let line = straighten(r, ys[i]);
        let same_side = |center: Point| preserve_side(&r.old, &line, project(center, u));
        let edit = splice(t, r, &line, u, gates, q).filter(|p| {
            grid_points(p, q) != grid_points(&t.6, q)
                && vs.iter().all(|v| same_side(v.2))
                && fixed.iter().all(|(layers, b)| {
                    !layers.contains(&t.1) || same_side(((b[0] + b[2]) * 0.5, (b[1] + b[3]) * 0.5))
                })
        });
        let actual = if let Some(p) = edit {
            group.lines.push((r.trace, p));
            line
        } else {
            r.old.clone()
        };
        for j in 0..i {
            // Exact clearances on diagonal joins are checked by probe/commit.
            let sep = r.half + row[j].half + gap;
            if !ordered(&row[j].old, &r.old, sep) || !ordered(&chosen[j], &actual, sep) {
                return None;
            }
        }
        chosen.push(actual);
    }
    (!group.lines.is_empty()).then_some(group)
}

fn groups37(
    ts: &[TraceInput],
    vs: &[Via],
    gap: f64,
    ready: &Bound<'_, PyAny>,
    test: &Bound<'_, PyAny>,
    fixed: &[FixedCopper],
    mesh: &[Gates],
    q: f64,
) -> PyResult<(usize, Vec<Group>)> {
    let mut spans: Vec<_> = ts
        .iter()
        .enumerate()
        .filter(|(_, t)| !t.4)
        .flat_map(|(i, t)| trace_legs(i, t))
        .filter(|l| cross(l.axis, nearest_axis(l.axis)).abs() <= 0.1)
        .collect();
    spans.sort_by(|a, b| b.span.total_cmp(&a.span));
    let mut used = HashSet::new();
    let mut groups = Vec::new();
    let mut tried = 0;
    for (ix, &seed) in spans.iter().enumerate() {
        if seed.span < 2. || (ix % 8 == 0 && !ready.call0()?.is_truthy()?) {
            break;
        }
        if used.contains(&seed.trace) {
            continue;
        }
        let t = &ts[seed.trace];
        let Some(gates) = mesh.get(t.1) else { continue };
        let u = nearest_axis(seed.axis);
        let center = project(middle(seed), u).1;
        let mut section = interval(seed, u);
        let mut row = vec![lane(t, seed, u)];
        let mut nets = HashSet::from([t.2]);
        for &leg in &spans {
            let other = &ts[leg.trace];
            if other.1 != t.1
                || used.contains(&leg.trace)
                || nets.contains(&other.2)
                || cross(leg.axis, u).abs() > 0.1
                || (project(middle(leg), u).1 - center).abs() > 2.5
            {
                continue;
            }
            let (a, b) = interval(leg, u);
            let (lo, hi) = (section.0.max(a), section.1.min(b));
            if hi - lo < 1.2 {
                continue;
            }
            section = (lo, hi);
            row.push(lane(other, leg, u));
            nets.insert(other.2);
            if row.len() == 6 {
                break;
            }
        }
        if row.len() < 2 || row.iter().all(|r| r.old.len() < 4) {
            continue;
        }
        if !ready.call0()?.is_truthy()? {
            break;
        }
        row.sort_by(|a, b| a.center.total_cmp(&b.center));
        // Reserve the middle of the common trunk. The remaining length is
        // available to join each wire to its own two fixed endpoints.
        let trim = ((section.1 - section.0) * 0.2).min(0.6);
        section = (section.0 + trim, section.1 - trim);
        let Some(walls) = corridor(
            world((section.0, center), u),
            world((section.1, center), u),
            u,
            t.1,
            fixed,
            vs,
            Some(gates),
            q,
        ) else {
            continue;
        };
        let mut seen = HashSet::new();
        for blend in [1., 0.5, 0.] {
            let Some(ys) = heights(&row, section, walls, gap, blend) else {
                break;
            };
            if !seen.insert(ys.iter().map(|y| y.to_bits()).collect::<Vec<_>>()) {
                continue;
            }
            tried += 1;
            let Some(g) = proposal(ts, &row, &ys, u, gap, fixed, vs, gates, q) else {
                continue;
            };
            if !ready.call0()?.is_truthy()? {
                return Ok((tried, groups));
            }
            if probe(&g, ts, vs, test)? {
                used.extend(row.iter().map(|r| r.trace));
                groups.push(g);
                break;
            }
        }
    }
    Ok((tried, groups))
}

pub(in crate::humanize::collective::master) fn pass37(
    ts: &mut [TraceInput],
    vs: &mut [Via],
    enable: [bool; 6],
    gap: f64,
    ready: &Bound<'_, PyAny>,
    test: &Bound<'_, PyAny>,
    commit: &Bound<'_, PyAny>,
    progress: Option<&Bound<'_, PyAny>>,
    fixed: &[FixedCopper],
    mesh: &[Gates],
    q: f64,
) -> PyResult<(usize, usize)> {
    if !enable[2] || !ready.call0()?.is_truthy()? {
        return Ok((0, 0));
    }
    let result = groups37(ts, vs, gap, ready, test, fixed, mesh, q);
    reset(test)?;
    let (tried, groups) = result?;
    let base = metrics(ts, vs);
    let aligned = count(vs);
    let mut audit = Audit {
        ready,
        commit,
        energy: value(&base, aligned, &base, vs.len()),
        parallel: base.11,
        aligned,
        base,
    };
    // No partial acceptance of a bundle. Audit measures the whole drawing,
    // including untouched neighbours, before calling the physical validator.
    let done = audit.accept(ts, vs, &groups, 2)?;
    if let Some(p) = progress {
        p.call1((
            "master",
            1,
            "faixas37",
            tried,
            done,
            audit.parallel,
            audit.aligned,
            audit.energy,
        ))?;
    }
    Ok((tried, done))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn kink(i: i64, y: f64, reverse: bool) -> TraceInput {
        let mut p = vec![
            (0., y),
            (0.5, y + 0.5),
            (1., y),
            (8., y),
            (8.5, y + 0.5),
            (9., y),
        ];
        if reverse {
            p.reverse();
        }
        (i, 0, i, 0.2, false, false, p, (None, None), None)
    }

    #[test]
    fn forwards_and_backwards_enforce_mixed_widths() {
        let mut bounds = [(0., 4.), (-1., 4.), (-1., 1.5)];
        assert!(propagate(&mut bounds, &[0.5, 0.75]));
        assert_eq!(bounds, [(0., 0.25), (0.5, 0.75), (1.25, 1.5)]);
        bounds[2].1 = 1.2;
        assert!(!propagate(&mut bounds, &[0.5, 0.75]));
    }

    #[test]
    fn order_checked_at_bends_not_just_ends() {
        let a = [(0., 0.), (4., 0.)];
        let b = [(1., 1.), (2., 0.1), (3., 1.)];
        assert!(!ordered(&a, &b, 0.25));
        assert!(ordered(&a, &b, 0.05));
        assert!(!preserve_side(&a, &b, (2., 0.05)));
    }

    #[test]
    fn two_directions_fewer_bends_same_gates_and_anchors() {
        let ts = [kink(0, 0., false), kink(1, 1., true)];
        let u = (1., 0.);
        let row: Vec<_> = ts
            .iter()
            .enumerate()
            .map(|(i, t)| lane(t, trace_legs(i, t).next().unwrap(), u))
            .collect();
        let ys = heights(&row, (1., 8.), (-2., 3.), 0.2, 1.).unwrap();
        let mut gates = Gates::default();
        gates.push((4., -1.), (4., 2.));
        let g = proposal(&ts, &row, &ys, u, 0.2, &[], &[], &gates, 0.001).unwrap();
        assert_eq!(g.lines.len(), 2);
        assert!(g.holes.is_empty());
        for (i, p) in g.lines {
            let old = &ts[i].6;
            assert_eq!(p.first(), old.first());
            assert_eq!(p.last(), old.last());
            assert!(angles(&p).0 < angles(old).0);
            assert_eq!(gates.crossings(&p, 0.001), gates.crossings(old, 0.001));
            assert!(p.windows(2).all(|w| octilinear(sub(w[1], w[0]))));
        }
    }

    #[test]
    fn gate_or_via_side_change_blocks_shortcut() {
        let t = kink(0, 0., false);
        let u = (1., 0.);
        let r = lane(&t, trace_legs(0, &t).next().unwrap(), u);
        let line = straighten(&r, 0.);
        let mut gates = Gates::default();
        assert!(splice(&t, &r, &line, u, &gates, 0.001).is_some());
        gates.push((0.4, 0.15), (0.4, 0.65));
        assert!(splice(&t, &r, &line, u, &gates, 0.001).is_none());
        let via = (0, 42, (0.5, 0.25), 0.05, false);
        assert!(proposal(
            &[t],
            &[r],
            &[0.],
            u,
            0.2,
            &[],
            &[via],
            &Gates::default(),
            0.001
        )
        .is_none());
    }
}
