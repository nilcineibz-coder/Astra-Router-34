//! Master lanes for the display geometry; no access to the search state.
use super::*;
mod geometry25;
mod regional26;
const PHASE: usize = 8;
fn value(q: &Metrics, pairs: usize, base: &Metrics, holes: usize) -> f64 {
    let rel = |x: f64, b: f64| x / b.max(1e-6);
    -0.30 * rel(q.11, base.11.max(1.))
        + 0.25
            * rel(
                q.10.unwrap_or_default(),
                base.10.unwrap_or_default().max(0.1),
            )
        + 0.20 * rel(q.1, base.1.max(1.))
        - 0.15 * pairs as f64 / holes.max(1) as f64
        + 0.05 * rel(q.8, base.8.max(1.))
        + 0.05 * q.6 as f64 / base.7.max(1) as f64
}
fn clean(p: &[Point]) -> Vec<Point> {
    let mut out = Vec::new();
    for &x in p {
        if out.last().is_some_and(|&y| dist(x, y) < 1e-7) {
            continue;
        }
        while out.len() > 1 {
            let n = out.len();
            if dot(unit(sub(out[n - 1], out[n - 2])), unit(sub(x, out[n - 1]))) < 1. - 1e-12 {
                break;
            }
            out.pop();
        }
        out.push(x);
    }
    out
}
fn allowed(t: &TraceInput, p: &[Point]) -> bool {
    if t.4 || p.len() < 2 || p.windows(2).any(|w| dist(w[0], w[1]) < 1e-5) {
        return false;
    }
    let (b, a, _) = angles(&t.6);
    let (nb, na, _) = angles(p);
    na <= a
        && nb <= b + 2
        && length(p) <= length(&t.6) * 1.12 + 0.05
        && keeps_pad_entries(t, &t.6, p)
}
// Offset of the straight portion of the master, clipped by diagonal joins.
// Neither anchor, including the very first and last pin, can move here.
fn lane(t: &TraceInput, l: Leg, axis: Point, offset: f64, wide: bool) -> Option<Vec<Point>> {
    let path = &t.6;
    let i = l.segment.saturating_sub(usize::from(wide));
    let j = (l.segment + 1 + usize::from(wide)).min(path.len() - 1);
    let (a, b) = (path[i], path[j]);
    let u = if dot(sub(b, a), axis) < 0. {
        mul(axis, -1.)
    } else {
        axis
    };
    let n = normal(axis);
    let da = offset - dot(a, n);
    let db = offset - dot(b, n);
    if dot(sub(b, a), u) - da.abs() - db.abs() < 0.8 {
        return None;
    }
    let mut pts = path[..=i].to_vec();
    pts.push(add(a, add(mul(u, da.abs()), mul(n, da))));
    pts.push(add(b, sub(mul(n, db), mul(u, db.abs()))));
    pts.extend_from_slice(&path[j..]);
    let p = clean(&pts);
    (p != *path && allowed(t, &p)).then_some(p)
}
fn pair_span(a: Leg, b: Leg) -> f64 {
    if cross(a.axis, b.axis).abs() > 0.035 {
        return 0.;
    }
    let n = normal(a.axis);
    let sep = dot(sub(middle(a), middle(b)), n).abs();
    if sep > 2.5 || sep < EPS {
        return 0.;
    }
    let (x, y) = interval(a, a.axis);
    let (s, t) = interval(b, a.axis);
    let v = y.min(t) - x.max(s);
    if v >= 0.55 * a.span.min(b.span) {
        v
    } else {
        0.
    }
}
fn gain(t: &TraceInput, p: &[Point], guide: Leg, l: Leg) -> f64 {
    let mut tmp = t.clone();
    tmp.6 = p.to_vec();
    let common = trace_legs(l.trace, &tmp)
        .map(|b| pair_span(guide, b))
        .sum::<f64>();
    let old = trace_legs(l.trace, t)
        .map(|b| pair_span(guide, b))
        .sum::<f64>();
    let (b, _, s) = angles(&t.6);
    let (nb, _, ns) = angles(p);
    common - old - 0.85 * (nb as f64 - b as f64) - (length(p) - length(&t.6)).max(0.)
        + 0.12 * (ns - s)
}
fn probe(g: &Group, ts: &[TraceInput], vs: &[Via], test: &Bound<'_, PyAny>) -> PyResult<bool> {
    let edits: Vec<_> = g
        .lines
        .iter()
        .map(|(i, p)| (ts[*i].0, p, ts[*i].3))
        .collect();
    let holes: Vec<_> = g.holes.iter().map(|&(i, x)| (vs[i].0, x)).collect();
    test.call1((edits, holes))?.is_truthy()
}
fn reset(test: &Bound<'_, PyAny>) -> PyResult<()> {
    test.call0()?;
    Ok(())
}
fn corridors(
    ts: &[TraceInput],
    vs: &[Via],
    scale: f64,
    gap: f64,
    test: &Bound<'_, PyAny>,
    ready: &Bound<'_, PyAny>,
) -> PyResult<Vec<Group>> {
    let mut legs: Vec<_> = ts
        .iter()
        .enumerate()
        .flat_map(|(i, t)| trace_legs(i, t))
        .collect();
    legs.sort_by(|a, b| b.span.total_cmp(&a.span));
    let mut used = HashSet::new();
    let mut out = vec![];
    let mut attempts = 0;
    for (idx, &seed) in legs.iter().enumerate() {
        if idx % 12 == 0 && !ready.call0()?.is_truthy()? || attempts > 3200 {
            break;
        }
        if seed.span < 1.5 || used.contains(&seed.trace) {
            continue;
        }
        let u = nearest_axis(seed.axis);
        let n = normal(u);
        if cross(seed.axis, u).abs() > 0.12 {
            continue;
        }
        let (x, y) = interval(seed, u);
        let center = dot(middle(seed), n);
        let mut near = vec![];
        for &l in &legs {
            let t = &ts[l.trace];
            if l.trace == seed.trace
                || t.1 != ts[seed.trace].1
                || t.2 == ts[seed.trace].2
                || t.4
                || used.contains(&l.trace)
                || cross(l.axis, u).abs() > std::f64::consts::FRAC_1_SQRT_2 + EPS
            {
                continue;
            }
            let d = dot(middle(l), n) - center;
            if d.abs() > scale || d.abs() < EPS {
                continue;
            }
            let (s, e) = interval(l, u);
            let common = y.min(e) - x.max(s);
            if common < 0.2 * l.span.min(seed.span) {
                continue;
            }
            near.push((d, l, common));
        }
        near.sort_by(|a, b| a.0.abs().total_cmp(&b.0.abs()).then(b.2.total_cmp(&a.2)));
        for side in [-1., 1.] {
            let mut members = Vec::new();
            let mut ids = HashSet::new();
            let mut offset = ts[seed.trace].3 * 0.5;
            for &(d, l, _) in &near {
                if d * side <= 0. || !ids.insert(l.trace) {
                    continue;
                }
                let w = ts[l.trace].3;
                let mid = offset + gap + 0.025 + w * 0.5;
                members.push((l, d, side * mid));
                offset = mid + w * 0.5;
                if members.len() == 5 {
                    break;
                }
            }
            // Probe the whole fan before trying individual alternatives. Back off
            // the displacement towards the original lane if a fixed obstacle intervenes.
            let mut plans = vec![];
            for &(l, d, target) in &members {
                let t = &ts[l.trace];
                if pair_span(seed, l) > 0. && octilinear(l.axis) {
                    continue;
                }
                let mut options = vec![];
                for f in [1., 0.66, 0.33, 0.] {
                    let off = center + target * f + d * (1. - f);
                    for wide in [false, true] {
                        if let Some(p) = lane(t, l, u, off, wide) {
                            let score = gain(t, &p, seed, l);
                            if score > 0.05 && !options.iter().any(|(_, q)| q == &p) {
                                options.push((score, p))
                            }
                        }
                    }
                    if let Some(p) = fit(t, l, u, off, scale) {
                        let score = gain(t, &p, seed, l);
                        if score > 0.05 && !options.iter().any(|(_, q)| q == &p) {
                            options.push((score, p))
                        }
                    }
                }
                options.sort_by(|a, b| b.0.total_cmp(&a.0));
                if !options.is_empty() {
                    plans.push((l.trace, options))
                }
            }
            if plans.is_empty() {
                continue;
            }
            let mut hit = false;
            if plans.len() > 1 {
                for k in 0..2 {
                    let mut g = Group::default();
                    for (j, opts) in &plans {
                        g.lines.push((*j, opts[k.min(opts.len() - 1)].1.clone()))
                    }
                    attempts += 1;
                    if probe(&g, ts, vs, test)? {
                        used.extend(g.lines.iter().map(|x| x.0));
                        out.push(g);
                        hit = true;
                        break;
                    }
                }
            }
            if !hit {
                for (j, opts) in plans {
                    if used.contains(&j) {
                        continue;
                    }
                    for (_, p) in opts.into_iter().take(5) {
                        attempts += 1;
                        let g = Group {
                            lines: vec![(j, p)],
                            holes: vec![],
                        };
                        if probe(&g, ts, vs, test)? {
                            used.insert(j);
                            out.push(g);
                            hit = true;
                            break;
                        }
                    }
                }
            }
            if hit {
                used.insert(seed.trace);
            }
        }
    }
    Ok(out)
}

fn via_groups(
    joint: bool,
    ts: &[TraceInput],
    vs: &[Via],
    gap: f64,
    test: &Bound<'_, PyAny>,
    ready: &Bound<'_, PyAny>,
) -> PyResult<Vec<Group>> {
    let mut used = HashSet::new();
    let mut locked = HashSet::new();
    let mut gs = vec![];
    let mut choices = vec![];
    for (i, v) in vs.iter().enumerate() {
        for n in axes() {
            let ids: Vec<_> = vs
                .iter()
                .enumerate()
                .filter(|(_, w)| {
                    dist(v.2, w.2) < 5. && dot(n, sub(w.2, v.2)).abs() <= 2. * (gap + v.3)
                })
                .map(|(j, _)| j)
                .collect();
            if ids.len() < 2 {
                continue;
            }
            let centroid = ids.iter().map(|&j| dot(n, vs[j].2)).sum::<f64>() / ids.len() as f64;
            let mut targets=vec![dot(n,v.2),centroid];
            if joint {
                let mut sorted:Vec<_>=ids.iter().map(|&j|dot(n,vs[j].2)).collect();
                sorted.sort_by(f64::total_cmp);
                let median=sorted[sorted.len()/2];
                if targets.iter().all(|t|(t-median).abs()>0.001){targets.push(median)}
            }
            for target in targets {
                let mut group = Group::default();
                let mut paths = std::collections::BTreeMap::new();
                let mut cost = 0.;
                for &k in &ids {
                    let hole = vs[k];
                    let dx = target - dot(n, hole.2);
                    if hole.4 || dx.abs() < 0.001 || dx.abs() > hole.3 + gap {
                        continue;
                    }
                    let pos = add(hole.2, mul(n, dx));
                    let Some(lines) = via_proposal(hole, pos, ts) else {
                        continue;
                    };
                    let mut updated = vec![];
                    for (w, p) in &lines {
                        let j = ts.binary_search_by_key(w, |t| t.0).unwrap();
                        let t = &ts[j];
                        let mut q = paths.get(&j).cloned().unwrap_or_else(|| t.6.clone());
                        for e in [0, p.len() - 1] {
                            if p[e] != t.6[e] {
                                q[e] = p[e]
                            }
                        }
                        if joint {geometry25::elbow(t,&mut q);}
                        if !allowed(t, &q) {
                            break;
                        }
                        updated.push((j, q))
                    }
                    if updated.len() == lines.len() {
                        cost += dx.abs();
                        paths.extend(updated);
                        group.holes.push((k, pos));
                    }
                }
                if group.holes.is_empty() {
                    continue;
                }
                group.lines = paths.into_iter().collect();
                let mut delta = 0i32;
                for &(k, p) in &group.holes {
                    for (j, w) in vs.iter().enumerate() {
                        if j == k || dist(vs[k].2, w.2) > 7. {
                            continue;
                        }
                        let other = group.holes.iter().find(|e| e.0 == j);
                        if other.is_some() && j < k {
                            continue;
                        }
                        delta += aligned(p, other.map_or(w.2, |e| e.1)) as i32
                            - aligned(vs[k].2, w.2) as i32;
                    }
                }
                for (j, p) in &group.lines {
                    let t = &ts[*j];
                    let lost = angles(&t.6).2 - angles(p).2;
                    cost += 0.8 * lost.max(0.) + (length(p) - length(&t.6)).max(0.);
                }
                let score = delta as f64 - 1.8 * cost;
                if score > 0.1 {
                    choices.push((score, i, group))
                }
            }
        }
    }
    choices.sort_by(|a, b| b.0.total_cmp(&a.0));
    for (_, i, g) in choices {
        if !ready.call0()?.is_truthy()? {
            break;
        }
        if locked.contains(&i)
            || g.lines.iter().any(|p| used.contains(&p.0))
            || g.holes.iter().any(|v| locked.contains(&v.0))
        {
            continue;
        }
        if probe(&g, ts, vs, test)? {
            used.extend(g.lines.iter().map(|p| p.0));
            locked.extend(g.holes.iter().map(|v| v.0));
            locked.insert(i);
            gs.push(g)
        }
    }
    Ok(gs)
}
fn shorten(
    ts: &[TraceInput],
    vs: &[Via],
    test: &Bound<'_, PyAny>,
    ready: &Bound<'_, PyAny>,
) -> PyResult<Vec<Group>> {
    let mut groups = vec![];
    for (i, t) in ts.iter().enumerate() {
        if i % 32 == 0 && !ready.call0()?.is_truthy()? {
            break;
        }
        if t.4 || t.6.len() < 4 {
            continue;
        }
        'wire: for span in (3..=6.min(t.6.len() - 1)).rev() {
            for j in 0..t.6.len() - span {
                let a = t.6[j];
                let b = t.6[j + span];
                let d = sub(b, a);
                let diag = mul((d.0.signum(), d.1.signum()), d.0.abs().min(d.1.abs()));
                for corner in [add(a, diag), sub(b, diag)] {
                    let mut tmp = t.6[..=j].to_vec();
                    tmp.push(corner);
                    tmp.extend_from_slice(&t.6[j + span..]);
                    let p = clean(&tmp);
                    if length(&p) + 0.01 >= length(&t.6)
                        || !allowed(t, &p)
                        || angles(&p).0 >= angles(&t.6).0
                    {
                        continue;
                    }
                    let g = Group {
                        lines: vec![(i, p)],
                        holes: vec![],
                    };
                    if probe(&g, ts, vs, test)? {
                        groups.push(g);
                        break 'wire;
                    }
                }
            }
        }
    }
    Ok(groups)
}
struct Audit<'a, 'py> {
    ready: &'a Bound<'py, PyAny>,
    commit: &'a Bound<'py, PyAny>,
    base: Metrics,
    energy: f64,
    parallel: f64,
    aligned: usize,
}
impl Audit<'_, '_> {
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
            for (i, p) in &g.lines {
                next[*i].6 = p.clone();
                edits.push((ts[*i].0, p.clone()));
            }
            for &(k, x) in &g.holes {
                holes[k].2 = x;
                moves.push((vs[k].0, Some(x)));
            }
        }
        let b = metrics(&next, &holes);
        let pairs = count(&holes);
        let e = value(&b, pairs, &self.base, vs.len());
        // Trade curvature against continuity within a copper and angle envelope.
        if b.4 <= self.base.4
            && b.8 <= 1.04 * self.base.8
            && b.1 <= 1.08 * self.base.1 + EPS
            && b.3 + 0.5 >= self.base.3
            && b.11 >= self.parallel * 0.997
            && b.11 + EPS >= self.base.11
            && pairs >= self.aligned
            && e + 1e-9 < self.energy
            && self
                .commit
                .call1((PHASE, &edits, &moves, Vec::<WidthEdit>::new()))?
                .is_truthy()?
        {
            ts.clone_from_slice(&next);
            vs.clone_from_slice(&holes);
            self.energy = e;
            self.parallel = b.11;
            self.aligned = pairs;
            return Ok(gs.len());
        }
        if depth == 0 || gs.len() == 1 {
            return Ok(0);
        }
        let (a, b) = gs.split_at(gs.len() / 2);
        Ok(self.accept(ts, vs, a, depth - 1)? + self.accept(ts, vs, b, depth - 1)?)
    }
}
pub(in crate::humanize) fn run(
    ts: &mut [TraceInput],
    vs: &mut [Via],
    enable: [bool; 6],
    gap: f64,
    ready: &Bound<'_, PyAny>,
    test: &Bound<'_, PyAny>,
    commit: &Bound<'_, PyAny>,
    progress: Option<&Bound<'_, PyAny>>,
    mode:u8, fixed:&[FixedCopper], mesh:&[Gates], quantum:f64, faixas37:bool,
) -> PyResult<Phase> {
    let now = Instant::now();
    // Establish the audit baseline only after the validated collective edits.
    // This pass shares the projection budget and cannot extend the deadline.
    let prior = if faixas37 && mode == 27 && enable[2] && ready.call0()?.is_truthy()? {
        regional26::pass37(ts, vs, enable, gap, ready, test, commit, progress, fixed, mesh, quantum)?
    } else { (0, 0) };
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
    let (mut tried, mut done) = prior;
    for (option,stage,name,flag) in [(2,4,"projecao",2),(3,5,"dobras",2),(4,6,"fileiras",4)] {
        if (!matches!(mode,26|27|71..=73) && mode!=5 && mode!=option) || !enable[flag] {continue}
        if stage>4 {stage25(progress,mode,stage,name)?;}
        if !ready.call0()?.is_truthy()? {continue}
        let groups=if option==4 {via_groups(true,ts,vs,gap,test,ready)}
            else {geometry25::groups(ts,vs,gap,option==3,test,ready)};
        reset(test)?;
        let gs=groups?;
        let n=audit.accept(ts,vs,&gs,3)?;
        tried+=gs.len();done+=n;
        if let Some(p)=progress {p.call1(("master",1,name,gs.len(),n,audit.parallel,audit.aligned,audit.energy))?;}
    }
    stage25(progress,mode,7,"eixos")?;
    for sweep in 1..=4 {
        let old = done;
        for (name, scale) in [
            ("global", 10.),
            ("regional", 4.),
            ("vias", 0.),
            ("local", 2.5),
            ("encurtar", -1.),
        ] {
            if !ready.call0()?.is_truthy()? {
                break;
            }
            if !enable[if scale == 0. {
                4
            } else if scale < 0. {
                1
            } else {
                2
            }] {
                continue;
            }
            let groups = if scale > 0. {
                corridors(ts, vs, scale, gap, test, ready)
            } else if scale == 0. {
                via_groups(false,ts, vs, gap, test, ready)
            } else {
                shorten(ts, vs, test, ready)
            };
            reset(test)?;
            let gs = groups?;
            let n = audit.accept(ts, vs, &gs, 2)?;
            tried += gs.len();
            done += n;
            if let Some(p) = progress {
                p.call1((
                    "master",
                    sweep,
                    name,
                    gs.len(),
                    n,
                    audit.parallel,
                    audit.aligned,
                    audit.energy,
                ))?;
            }
        }
        if done == old {
            break;
        }
    }
    if matches!(mode,26|27|71..=73) && ready.call0()?.is_truthy()? {
        stage25(progress,mode,7,"regional26")?;
        let (a,n)=regional26::run(ts,vs,enable,gap,ready,test,commit,progress,fixed,mesh,quantum,mode)?;
        tried+=a;done+=n;
    }
    Ok((PHASE, tried, done, now.elapsed().as_secs_f64()))
}

#[cfg(test)]
mod tests {
    use super::*;
    fn line() -> TraceInput {
        (
            4,
            0,
            0,
            0.2,
            false,
            false,
            vec![(0., 0.), (18., 0.)],
            (None, None),
            None,
        )
    }
    #[test]
    fn master_keeps_ends_and_admits_two_bends() {
        let t = line();
        let l = trace_legs(0, &t).next().unwrap();
        let p = lane(&t, l, (1., 0.), 2.5, false).unwrap();
        assert_eq!(p, vec![(0., 0.), (2.5, 2.5), (15.5, 2.5), (18., 0.)]);
        // 3 mm adds 2*(sqrt(2)-1)*3 mm, above the 2.21 mm allowance.
        assert!(lane(&t, l, (1., 0.), 3., false).is_none());
        assert!(lane(&t, l, (1., 0.), 12., false).is_none());
    }
    #[test]
    fn rejects_locked_and_oversized_detours() {
        let mut t = line();
        let l = trace_legs(0, &t).next().unwrap();
        assert!(lane(&t, l, (1., 0.), 7., false).is_none());
        t.4 = true;
        assert!(lane(&t, l, (1., 0.), 1., false).is_none());
    }
    #[test]
    fn rewards_parallel_span_with_a_tradeoff() {
        let mut t = line();
        let mut b = line();
        b.0 = 8;
        b.2 = 1;
        b.6 = vec![(0., 4.), (18., 4.)];
        let base = metrics(&[t.clone(), b.clone()], &[]);
        let l = trace_legs(0, &t).next().unwrap();
        t.6 = lane(&t, l, (1., 0.), 2., false).unwrap();
        let next = metrics(&[t, b], &[]);
        assert!(next.11 > base.11 && next.1 > base.1);
        assert!(value(&next, 0, &base, 0) < value(&base, 0, &base, 0));
    }
}
