//! Regional finish on a disposable drawing. Never modifies negotiation state.
use super::*;
#[path = "pareto27.rs"]
mod pareto27;
#[path = "fences37.rs"]
mod fences37;
pub(super) use fences37::pass37;

// Cross sections of a corridor. The walls come from fixed copper and current
// holes. Sample on the routing mesh and between crossings. The midline is
// a directional approximation of a Voronoi axis, not a clearance certificate.
fn corridor(
    a: Point,
    b: Point,
    u: Point,
    layer: usize,
    fixed: &[FixedCopper],
    vs: &[Via],
    mesh: Option<&Gates>,
    q: f64,
) -> Option<(f64, f64)> {
    let n = normal(u);
    let center = dot(mul(add(a, b), 0.5), n);
    let mut samples = vec![0.2, 0.5, 0.8];
    let d = sub(b, a);
    if let Some(g) = mesh {
        for (id, _) in g.crossings(&[a, b], q) {
            let (p, r) = g.edges[id];
            let v = sub(r, p);
            let den = cross(d, v);
            if den.abs() > EPS {
                let t = cross(sub(p, a), v) / den;
                if (0.1..0.9).contains(&t) {
                    samples.push(t)
                }
            }
        }
    }
    let mut lo = center - 5.;
    let mut hi = center + 5.;
    let mut clip = |p: Point, rx: f64, ry: f64| {
        let half = rx * u.0.abs() + ry * u.1.abs();
        let delta = dot(sub(p, a), u);
        let span = dot(d, u);
        if !samples
            .iter()
            .any(|s| (delta - span * s).abs() <= half + 0.12)
        {
            return;
        }
        let y = dot(p, n);
        let h = rx * n.0.abs() + ry * n.1.abs();
        if y <= center {
            lo = lo.max(y + h)
        } else {
            hi = hi.min(y - h)
        }
    };
    for (layers, w) in fixed {
        if layers.contains(&layer) {
            clip(
                ((w[0] + w[2]) * 0.5, (w[1] + w[3]) * 0.5),
                (w[2] - w[0]) * 0.5,
                (w[3] - w[1]) * 0.5,
            )
        }
    }
    for v in vs {
        clip(v.2, v.3, v.3)
    }
    (hi > lo).then_some((lo, hi))
}
fn rough(p: &[Point]) -> f64 {
    let mut score = 0.;
    let mut last = 0.;
    for w in p.windows(3) {
        let a = sub(w[1], w[0]);
        let b = sub(w[2], w[1]);
        let turn = cross(unit(a), unit(b));
        if turn.abs() < 0.01 {
            continue;
        }
        score += 1. + 0.6 * (0.45 - norm(b)).max(0.) / 0.45;
        if last * turn < 0. && norm(a) < 1.5 {
            score += 0.85
        }
        last = turn;
    }
    score
}
fn cost(p: &[Point]) -> f64 {
    rough(p) + 0.4 * length(p) + 0.5 * (length(p) - angles(p).2)
}
fn bundle(
    mode: u8,
    ts: &[TraceInput],
    vs: &[Via],
    fixed: &[FixedCopper],
    mesh: &[Gates],
    quantum: f64,
    gap: f64,
    test: &Bound<'_, PyAny>,
    ready: &Bound<'_, PyAny>,
) -> PyResult<Vec<Group>> {
    let mut legs: Vec<_> = ts
        .iter()
        .enumerate()
        .filter(|(_, t)| !t.4)
        .flat_map(|(i, t)| trace_legs(i, t))
        .filter(|l| l.span > 1.3)
        .collect();
    legs.sort_by(|a, b| b.span.total_cmp(&a.span));
    let mut used = HashSet::new();
    let mut out = vec![];
    for (ix, &seed) in legs.iter().enumerate() {
        if ix % 16 == 0 && !ready.call0()?.is_truthy()? {
            break;
        }
        if used.contains(&seed.trace) || seed.span < 2. {
            continue;
        }
        let t = &ts[seed.trace];
        let u = nearest_axis(seed.axis);
        let n = normal(u);
        if cross(seed.axis, u).abs() > 0.16 {
            continue;
        }
        let center = dot(middle(seed), n);
        let (mut start, mut stop) = interval(seed, u);
        let mut row = vec![(seed, center)];
        let mut nets = HashSet::from([t.2]);
        for &l in &legs {
            let other = &ts[l.trace];
            if other.1 != t.1
                || nets.contains(&other.2)
                || used.contains(&l.trace)
                || cross(l.axis, u).abs() > 0.27
            {
                continue;
            }
            let y = dot(middle(l), n);
            if (y - center).abs() > if pareto27::field(mode) { 3.5 } else { 2.45 } {
                continue;
            }
            let (s, e) = interval(l, u);
            let (f, h) = (s.max(start), e.min(stop));
            if h - f < 1.2f64.max(0.36 * l.span.min(seed.span)) {
                continue;
            }
            start = f;
            stop = h;
            row.push((l, y));
            nets.insert(other.2);
            if row.len() >= 9 {
                break;
            }
        }
        if row.len() < 2 {
            continue;
        }
        row.sort_by(|a, b| a.1.total_cmp(&b.1));
        let xy = |s| add(mul(u, s), mul(n, center));
        let Some((lo, hi)) = corridor(
            xy(start),
            xy(stop),
            u,
            t.1,
            fixed,
            vs,
            mesh.get(t.1),
            quantum,
        ) else {
            continue;
        };
        let occupied = row.iter().map(|r| ts[r.0.trace].3).sum::<f64>();
        let size = row.len() as f64;
        let free = (hi - lo - occupied - 2. * gap) / (size - 1.);
        if free < gap {
            continue;
        }
        let (parallel, pitch_weight, path_weight, move_weight) = if pareto27::regional(mode) {
            pareto27::zone(&row, ts, free, gap).weights()
        } else {
            (0.9, 0.4, 1., 0.1)
        };
        let pitch = free.min((gap + 0.22).max(0.35));
        let width = occupied + pitch * (size - 1.);
        let mut off = -width / 2.;
        let offsets: Vec<_> = row
            .iter()
            .map(|(l, _)| {
                let w = ts[l.trace].3;
                let y = off + w / 2.;
                off += w + pitch;
                y
            })
            .collect();
        let min = lo + gap + width / 2.;
        let max = hi - gap - width / 2.;
        if min > max {
            continue;
        }
        let mean = row.iter().zip(&offsets).map(|(r, h)| r.1 - h).sum::<f64>() / size;
        let mid = (lo + hi) / 2.;
        let mut choices = vec![];
        for target in [
            mid,
            mean,
            0.65 * mean + 0.35 * mid,
            center - offsets[row.iter().position(|r| r.0.trace == seed.trace).unwrap()],
        ] {
            let base = target.clamp(min, max);
            let mut group = Group::default();
            let mut gain = 0.;
            let mut aligned = 0;
            let mut new = Vec::new();
            for (&(l, y), offset) in row.iter().zip(&offsets) {
                let tr = &ts[l.trace];
                let dest = base + offset;
                let shift = (dest - y).abs();
                if shift > 1.6 {
                    continue;
                }
                if shift < 0.003 && cross(l.axis, u).abs() < 0.001 {
                    aligned += 1;
                    new.push((l, l));
                    continue;
                }
                let best = [
                    fit(tr, l, u, dest, 2.),
                    lane(tr, l, u, dest, true),
                    lane(tr, l, u, dest, false),
                ]
                .into_iter()
                .flatten()
                .filter(|p| p.first() == tr.6.first() && p.last() == tr.6.last() && allowed(tr, p))
                .min_by(|p, q| cost(p).total_cmp(&cost(q)));
                if let Some(p) = best {
                    let mut tmp = tr.clone();
                    tmp.6 = p.clone();
                    let candidate = trace_legs(l.trace, &tmp)
                        .filter(|k| {
                            cross(k.axis, u).abs() < 0.001
                                && (dot(middle(*k), n) - dest).abs() < 0.003
                        })
                        .max_by(|a, b| a.span.total_cmp(&b.span));
                    if let Some(k) = candidate {
                        gain += path_weight * (cost(&tr.6) - cost(&p)) - move_weight * shift;
                        new.push((l, k));
                        aligned += 1;
                        group.lines.push((l.trace, p));
                    }
                }
            }
            if aligned < 2 || group.lines.is_empty() {
                continue;
            }
            for w in new.windows(2) {
                let (a, b) = (w[0], w[1]);
                let prev = (dot(sub(middle(a.0), middle(b.0)), n)).abs();
                let ideal = pitch + (ts[a.0.trace].3 + ts[b.0.trace].3) / 2.;
                let attraction = |x, y| {
                    if pareto27::field(mode) {
                        pareto27::affinity(x, y, ideal)
                    } else {
                        pair_span(x, y)
                    }
                };
                gain += parallel * (attraction(a.1, b.1) - attraction(a.0, b.0))
                    + pitch_weight
                        * ((prev - ideal).abs()
                            - (dot(sub(middle(a.1), middle(b.1)), n).abs() - ideal).abs());
            }
            if gain > 0.001 {
                choices.push((gain, group))
            }
        }
        choices.sort_by(|a, b| b.0.total_cmp(&a.0));
        for (_, g) in choices {
            if probe(&g, ts, vs, test)? {
                used.extend(row.iter().map(|r| r.0.trace));
                out.push(g);
                break;
            }
        }
    }
    Ok(out)
}
// Rebuild between frozen anchors. Alternative routes may cross other gates.
// No fixed pad, layer, via count or terminal may change.
fn rebuild(t: &TraceInput) -> Vec<Vec<Point>> {
    let mut options = Vec::new();
    let path = &t.6;
    if t.4 || path.len() < 3 {
        return vec![];
    }
    let before = cost(path);
    for i in 0..path.len() - 2 {
        for j in (i + 2..=(i + 9).min(path.len() - 1)).rev() {
            let (a, b) = (path[i], path[j]);
            let d = sub(b, a);
            if norm(d) < 0.1 {
                continue;
            }
            let mut offer = |pts: &[Point]| {
                let mut v = path[..=i].to_vec();
                v.extend_from_slice(pts);
                v.extend_from_slice(&path[j..]);
                let p = clean(&v);
                if p.first() != path.first()
                    || p.last() != path.last()
                    || !allowed(t, &p)
                    || angles(&p).0 > angles(path).0
                {
                    return;
                }
                let gain = before - cost(&p);
                if gain > 0.025 {
                    options.push((gain, p))
                }
            };
            if octilinear(d) {
                offer(&[])
            }
            let diag = mul((d.0.signum(), d.1.signum()), d.0.abs().min(d.1.abs()));
            offer(&[add(a, diag)]);
            offer(&[sub(b, diag)]);
            let rest = sub(d, diag);
            for frac in [0.25, 0.5, 0.75] {
                for (lead, other) in [(diag, rest), (rest, diag)] {
                    let p = add(a, mul(lead, frac));
                    offer(&[p, add(p, other)])
                }
            }
        }
    }
    options.sort_by(|a, b| b.0.total_cmp(&a.0));
    options.dedup_by(|a, b| a.1 == b.1);
    options.into_iter().take(10).map(|v| v.1).collect()
}
fn repair(
    ts: &[TraceInput],
    vs: &[Via],
    test: &Bound<'_, PyAny>,
    ready: &Bound<'_, PyAny>,
) -> PyResult<Vec<Group>> {
    let mut out = vec![];
    let mut used = HashSet::new();
    let mut jobs = vec![];
    for (i, t) in ts.iter().enumerate() {
        if i % 16 == 0 && !ready.call0()?.is_truthy()? {
            break;
        }
        let opts = rebuild(t);
        if let Some(p) = opts.first() {
            jobs.push((cost(&t.6) - cost(p), i, opts))
        }
    }
    jobs.sort_by(|a, b| b.0.total_cmp(&a.0));
    for (_, i, choices) in &jobs {
        if !ready.call0()?.is_truthy()? {
            break;
        }
        if used.contains(i) {
            continue;
        }
        let mut accepted = false;
        for p in choices {
            let g = Group {
                lines: vec![(*i, p.clone())],
                holes: vec![],
            };
            if probe(&g, ts, vs, test)? {
                used.insert(*i);
                out.push(g);
                accepted = true;
                break;
            }
        }
        if accepted {
            continue;
        }
        // A two-wire exchange can pass when neither edit alone is admissible.
        let near = |j: usize| {
            ts[*i].1 == ts[j].1
                && ts[j]
                    .6
                    .iter()
                    .any(|x| ts[*i].6.iter().any(|y| dist(*x, *y) < 2.))
        };
        let candidates: Vec<_> = jobs
            .iter()
            .filter(|(_, j, _)| i != j && !used.contains(j) && near(*j))
            .take(3)
            .collect();
        'exchange: for (_, j, other) in candidates {
            for p in choices.iter().take(2) {
                for q in other.iter().take(2) {
                    let g = Group {
                        lines: vec![(*i, p.clone()), (*j, q.clone())],
                        holes: vec![],
                    };
                    if probe(&g, ts, vs, test)? {
                        used.extend([*i, *j]);
                        out.push(g);
                        break 'exchange;
                    }
                }
            }
        }
    }
    Ok(out)
}
fn energy(
    m: &Metrics,
    pairs: usize,
    b: &Metrics,
    aligned: usize,
    roughness: f64,
    initial: f64,
) -> f64 {
    let rel = |a: f64, b: f64| (a - b) / b.max(0.01);
    -0.30 * (m.11 - b.11) / b.11.max(1.)
        + 0.25 * (0.6 * rel(m.1, b.1) + 0.4 * rel(roughness, initial))
        + 0.20 * rel(m.10.unwrap_or(0.), b.10.unwrap_or(0.))
        - 0.15 * (pairs as f64 - aligned as f64) / aligned.max(1) as f64
        + 0.10 * rel(m.8, b.8)
}
struct Guard<'a, 'py> {
    memory: pareto27::Memory,
    ready: &'a Bound<'py, PyAny>,
    commit: &'a Bound<'py, PyAny>,
    base: Metrics,
    pairs: usize,
    initial: f64,
    score: f64,
    current: usize,
    parallel: f64,
}
fn rough_sum(ts: &[TraceInput]) -> f64 {
    ts.iter().map(|t| rough(&t.6)).sum()
}
impl Guard<'_, '_> {
    fn accept(
        &mut self,
        ts: &mut [TraceInput],
        vs: &mut [Via],
        gs: &[Group],
        depth: usize,
    ) -> PyResult<usize> {
        if gs.is_empty() || !self.ready.call0()?.is_truthy()? {
            return Ok(0);
        }
        let mut next = ts.to_vec();
        let mut holes = vs.to_vec();
        let mut edits = vec![];
        let mut moves = vec![];
        for g in gs {
            for &(i, ref p) in &g.lines {
                next[i].6 = p.clone();
                edits.push((ts[i].0, p.clone()))
            }
            for &(i, at) in &g.holes {
                holes[i].2 = at;
                moves.push((vs[i].0, Some(at)))
            }
        }
        let m = metrics(&next, &holes);
        let pairs = count(&holes);
        let eligible = self.eligible(&m, pairs);
        if !self.memory.permits(&m, pairs) {
            self.memory.veto += 1;
        }
        let score = if eligible {
            self.assess(&next, &m, pairs).0
        } else {
            f64::INFINITY
        };
        if score + 1e-8 < self.score
            && self.ready.call0()?.is_truthy()?
            && self
                .commit
                .call1((PHASE, edits, moves, Vec::<WidthEdit>::new()))?
                .is_truthy()?
        {
            self.memory.record(&m, pairs);
            self.score = score;
            self.parallel = m.11;
            self.current = pairs;
            ts.clone_from_slice(&next);
            vs.copy_from_slice(&holes);
            return Ok(gs.len());
        }
        if depth == 0 || gs.len() < 2 {
            return Ok(0);
        }
        let (a, b) = gs.split_at(gs.len() / 2);
        Ok(self.accept(ts, vs, a, depth - 1)? + self.accept(ts, vs, b, depth - 1)?)
    }
}
pub(super) fn run(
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
    mode: u8,
) -> PyResult<(usize, usize)> {
    let base = metrics(ts, vs);
    let pairs = count(vs);
    let mut guard = Guard {
        memory: pareto27::Memory::new(mode, ts, &base, gap, pairs),
        ready,
        commit,
        parallel: base.11,
        base,
        pairs,
        initial: rough_sum(ts),
        score: 0.,
        current: pairs,
    };
    let mut attempted = 0;
    let mut done = 0;
    for pass in 1..=3 {
        let old = done;
        for (name, flag) in [
            ("eixos_alternativos", 3),
            ("corredores26", 2),
            ("regiao26", 1),
            ("vias26", 4),
        ] {
            if flag == 3 && (mode != 27 || pass != 1) {
                continue;
            }
            if !enable[if flag == 3 { 2 } else { flag }] || !ready.call0()?.is_truthy()? {
                continue;
            }
            let pending = match flag {
                3 => bundle(26, ts, vs, fixed, mesh, q, gap, test, ready),
                2 => bundle(mode, ts, vs, fixed, mesh, q, gap, test, ready),
                1 => repair(ts, vs, test, ready),
                _ => via_groups(true, ts, vs, gap, test, ready),
            };
            reset(test)?;
            let gs = pending?;
            let n = guard.choose(ts, vs, &gs)?;
            attempted += gs.len();
            done += n;
            if let Some(p) = progress {
                p.call1((
                    "master",
                    pass,
                    name,
                    gs.len(),
                    n,
                    guard.parallel,
                    guard.current,
                    guard.score,
                ))?;
            }
        }
        if done == old {
            break;
        }
    }
    if mode != 26 {
        if let Some(p) = progress {
            let m = &guard.memory;
            p.call1((
                "report27",
                mode,
                m.peak,
                m.veto,
                m.examined,
                m.frontier,
                m.initial_field,
                pareto27::total(ts, gap),
            ))?;
        }
    }
    Ok((attempted, done))
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn center_accounts_for_walls_and_layers() {
        let walls = vec![
            (vec![0], [1., -4., 6., -2.]),
            (vec![0], [1., 3., 6., 5.]),
            (vec![1], [1., 1., 6., 2.]),
        ];
        let c = corridor((0., 0.), (7., 0.), (1., 0.), 0, &walls, &[], None, 0.001).unwrap();
        assert_eq!(c, (-2., 3.));
    }
    #[test]
    fn rebuild_escapes_gate_and_keeps_ends() {
        let mut t: TraceInput = (
            0,
            0,
            0,
            0.2,
            false,
            false,
            vec![(0., 0.), (2., 2.), (4., 2.), (6., 0.)],
            (None, None),
            None,
        );
        let mut m = Gates::default();
        m.push((3., 1.), (3., 3.));
        let opts = rebuild(&t);
        assert!(opts
            .iter()
            .any(|p| p == &vec![(0., 0.), (6., 0.)]
                && m.crossings(p, 0.001) != m.crossings(&t.6, 0.001)));
        t.4 = true;
        assert!(rebuild(&t).is_empty());
    }
    #[test]
    fn penalize_short_reversals() {
        assert!(
            rough(&[(0., 0.), (1., 0.), (1.1, 0.1), (2., 0.1)])
                > rough(&[(0., 0.), (1., 0.), (2., 1.), (3., 1.)])
        );
    }
}
