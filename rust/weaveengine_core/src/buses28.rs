//! Joint phase-one routing over the legal alternatives of each connection.
//! Layer and edge are flattened by the caller. No map mutation or invented vias.
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::collections::{BTreeMap, BTreeSet};
type P = (f64, f64);
type Step = (usize, P, bool); // gate id, midpoint, transit (not a pad terminal)
type Path = (f64, Vec<Step>);
type Wire = (i64, i64, f64, P, P, usize, Vec<Path>); // id, net, weight, endpoints, ICM choice, alternatives
type Key = (usize, usize);
type Charges = Vec<(Key, Key, f64)>;
type Plan = Vec<(Vec<i64>, Vec<usize>)>;
type Stats = BTreeMap<String, usize>;
const EPS: f64 = 1e-8;
fn sub(a: P, b: P) -> P {
    (a.0 - b.0, a.1 - b.1)
}
fn dot(a: P, b: P) -> f64 {
    a.0 * b.0 + a.1 * b.1
}
fn norm(a: P) -> f64 {
    a.0.hypot(a.1)
}
fn unit(a: P) -> P {
    let n = norm(a).max(EPS);
    (a.0 / n, a.1 / n)
}
fn side(u: P, p: P) -> f64 {
    u.0 * p.1 - u.1 * p.0
}
fn ordered(w: &Wire, u: P) -> (P, P) {
    if dot(sub(w.4, w.3), u) >= 0. {
        (w.3, w.4)
    } else {
        (w.4, w.3)
    }
}
fn compatible(a: &Wire, b: &Wire, u: P, pitch: f64) -> bool {
    if a.1 == b.1 {
        return false;
    }
    let (s, t) = ordered(a, u);
    let (x, y) = ordered(b, u);
    let v = unit(sub(t, s));
    let w = unit(sub(y, x));
    let (i, j) = (side(u, sub(s, x)), side(u, sub(t, y)));
    dot(v, w) > 0.82
        && dot(v, u) > 0.65
        && dot(w, u) > 0.65
        && !(i * j < 0. && i.abs().min(j.abs()) > pitch * 0.25)
}
#[derive(Clone, Copy)]
struct Hit {
    key: Key,
    at: usize,
    rev: bool,
}
fn step(route: &[Step], hit: Hit, offset: isize) -> Option<Step> {
    let idx = hit.at as isize + if hit.rev { -offset } else { offset };
    route.get(idx as usize).copied().filter(|r| r.2)
}
struct Network<'a> {
    wires: &'a [Wire],
    sel: Vec<usize>,
    load: Vec<f64>,
    cap: Vec<f64>,
    forecast: BTreeMap<usize, f64>,
    conflicts: BTreeMap<Key, Vec<(Key, f64)>>,
    lambda: f64,
    pitch: f64,
}
impl Network<'_> {
    fn path(&self, h: Hit) -> &[Step] {
        &self.wires[h.key.0].6[h.key.1].1
    }
    fn trunk(&self, members: &[Hit]) -> Vec<Step> {
        let run = |pos: isize| {
            let g = step(self.path(members[0]), members[0], pos)?;
            members[1..]
                .iter()
                .all(|&h| step(self.path(h), h, pos).is_some_and(|x| x.0 == g.0))
                .then_some(g)
        };
        let mut first = 0;
        while run(first - 1).is_some() {
            first -= 1
        }
        (first..).map_while(run).collect()
    }
    fn crossings(&self, picks: &BTreeMap<usize, usize>, old: bool) -> f64 {
        let mut total = 0.;
        for (&w, &new) in picks {
            let ci = if old { self.sel[w] } else { new };
            if let Some(row) = self.conflicts.get(&(w, ci)) {
                for &((other, j), penalty) in row {
                    let local = picks.get(&other);
                    if local.is_some() && w > other {
                        continue;
                    }
                    if j == if old {
                        self.sel[other]
                    } else {
                        *local.unwrap_or(&self.sel[other])
                    } {
                        total += penalty
                    }
                }
            }
        }
        total
    }
    // Compare the complete exchange against the current selection, including
    // traffic outside the bundle. Contributions to preexisting excess may fall,
    // but no gate may acquire new excess.
    fn exchange(&self, group: &[Hit]) -> Option<(f64, Vec<usize>)> {
        let trunk = self.trunk(group);
        if trunk.len() < 3 {
            return None;
        }
        let axis = sub(trunk.last()?.1, trunk[0].1);
        let span = norm(axis);
        let u = unit(axis);
        if span < 3. * self.pitch {
            return None;
        }
        let mut picks = BTreeMap::new();
        let mut delta = BTreeMap::<usize, f64>::new();
        let mut cost = 0.;
        let mut width = 0.;
        let mut changed = 0;
        for (i, h) in group.iter().enumerate() {
            let (w, ci) = h.key;
            let wire = &self.wires[w];
            if group[..i]
                .iter()
                .any(|x| !compatible(wire, &self.wires[x.key.0], u, self.pitch))
            {
                return None;
            }
            if picks.insert(w, ci).is_some() {
                return None;
            }
            width += wire.2;
            let old = self.sel[w];
            if ci == old {
                continue;
            }
            changed += 1;
            let (a, b) = (&wire.6[old], &wire.6[ci]);
            cost += b.0 - a.0;
            for &g in &a.1 {
                *delta.entry(g.0).or_default() -= wire.2
            }
            for &g in &b.1 {
                *delta.entry(g.0).or_default() += wire.2
            }
        }
        let mut risk = 0.;
        for &(g, _, _) in &trunk {
            let final_load = self.load[g] + delta.get(&g).copied().unwrap_or(0.);
            if self.cap[g] + EPS < final_load.max(width) {
                return None;
            }
            risk += self.forecast[&g] / self.cap[g].max(EPS);
        }
        for (&g, &d) in &delta {
            if d > EPS && self.load[g] + d > self.cap[g] + EPS {
                return None;
            }
        }
        let before = self.crossings(&picks, true);
        let after = self.crossings(&picks, false);
        if after > before + EPS {
            return None;
        }
        // Only pay for genuinely new common length. Do not reward switching
        // between equivalent alternatives already following this corridor.
        let keys: Vec<_> = trunk.iter().map(|r| r.0).collect();
        let common = group
            .iter()
            .filter(|h| {
                let w = h.key.0;
                contains(&self.wires[w].6[self.sel[w]].1, &keys)
            })
            .count();
        let extra = group.len() - common.max(1);
        if changed > 0 && extra == 0 {
            return None;
        }
        let benefit = 0.18 * span * (extra as f64) / (1. + 0.35 * risk / keys.len() as f64);
        let net = benefit - cost + self.lambda * (before - after);
        if changed > 0 && net <= EPS {
            return None;
        }
        Some((net, keys))
    }
    fn install(&mut self, group: &[Hit]) -> usize {
        let mut changed = 0;
        for h in group {
            let (w, ci) = h.key;
            let old = self.sel[w];
            if ci == old {
                continue;
            }
            let wire = &self.wires[w];
            changed += 1;
            for g in &wire.6[old].1 {
                self.load[g.0] -= wire.2
            }
            for g in &wire.6[ci].1 {
                self.load[g.0] += wire.2
            }
            self.sel[w] = ci;
        }
        changed
    }
}
fn contains(path: &[Step], keys: &[usize]) -> bool {
    !keys.is_empty()
        && path.windows(keys.len()).any(|part| {
            part.iter().map(|x| x.0).eq(keys.iter().copied())
                || part.iter().rev().map(|x| x.0).eq(keys.iter().copied())
        })
}
#[pyfunction]
pub fn plan28(
    wires: Vec<Wire>,
    cap: Vec<f64>,
    held: Vec<f64>,
    charges: Charges,
    pitch: f64,
    lambda: f64,
) -> PyResult<(Vec<usize>, Plan, Stats)> {
    let err = || PyValueError::new_err("Invalid corridor dimensions");
    if cap.len() != held.len()
        || !pitch.is_finite()
        || pitch <= 0.
        || !lambda.is_finite()
        || lambda < 0.
    {
        return Err(err());
    }
    let mut conflicts = BTreeMap::<Key, Vec<(Key, f64)>>::new();
    for (a, b, c) in charges {
        if [a, b]
            .iter()
            .any(|&(i, j)| i >= wires.len() || j >= wires[i].6.len())
            || !c.is_finite()
        {
            return Err(err());
        }
        conflicts.entry(a).or_default().push((b, c));
        conflicts.entry(b).or_default().push((a, c))
    }
    let mut map = BTreeMap::<[usize; 3], Vec<Hit>>::new();
    let mut forecast = BTreeMap::new();
    let mut load = held;
    for (i, w) in wires.iter().enumerate() {
        if w.5 >= w.6.len() || !w.2.is_finite() || w.2 <= 0. {
            return Err(err());
        }
        let best = w.6.iter().map(|c| c.0).fold(f64::INFINITY, f64::min);
        let shares: Vec<_> =
            w.6.iter()
                .map(|c| 1. / (1. + (c.0 - best) / pitch.max(lambda)))
                .collect();
        let sum = shares.iter().sum::<f64>();
        for (j, (cost, path)) in w.6.iter().enumerate() {
            if !cost.is_finite() {
                return Err(err());
            }
            for &(g, _, gate) in path {
                if g >= cap.len() || cap[g].is_nan() || !load[g].is_finite() {
                    return Err(err());
                }
                if j == w.5 {
                    load[g] += w.2
                }
                if gate {
                    *forecast.entry(g).or_insert(0.) += w.2 * shares[j] / sum
                }
            }
            for (at, triple) in path.windows(3).enumerate() {
                if !triple.iter().all(|g| g.2) {
                    continue;
                }
                let [a, b, c] = [triple[0].0, triple[1].0, triple[2].0];
                if a == c {
                    continue;
                }
                let rev = a > c;
                let seed = [a.min(c), b, a.max(c)];
                map.entry(seed).or_default().push(Hit {
                    key: (i, j),
                    at: if rev { at + 2 } else { at },
                    rev,
                });
            }
        }
    }
    let sel = wires.iter().map(|w| w.5).collect();
    let mut net = Network {
        wires: &wires,
        sel,
        load,
        cap,
        forecast,
        conflicts,
        lambda,
        pitch,
    };
    let mut queue = vec![];
    for (seed, hits) in map {
        if hits.len() < 2 || hits.iter().all(|h| h.key.0 == hits[0].key.0) {
            continue;
        }
        let capacity = seed
            .iter()
            .map(|&g| net.cap[g])
            .fold(f64::INFINITY, f64::min);
        let demand = seed.iter().map(|g| net.forecast[g]).sum::<f64>() / 3.;
        let p = net.path(hits[0]);
        let h = hits[0];
        let span = norm(sub(step(p, h, 2).unwrap().1, step(p, h, 0).unwrap().1));
        if capacity > 0. {
            queue.push((span * demand.min(capacity), seed, hits))
        }
    }
    queue.sort_by(|a, b| b.0.total_cmp(&a.0).then(a.1.cmp(&b.1)));
    let mut plan = vec![];
    let mut locked = BTreeSet::new();
    let mut changed = 0;
    let mut trials = 0;
    let mut seen = BTreeSet::new();
    let corridors = queue.len();
    // Bound the combinatorial search by alternatives per connection, members
    // and evaluated moves. The demand map itself always covers all candidates.
    for (_, _, hits) in queue {
        if trials >= 40000 {
            break;
        }
        let mut choices = BTreeMap::<usize, Vec<Hit>>::new();
        for h in hits {
            let i = h.key.0;
            if !locked.contains(&i) {
                choices.entry(i).or_default().push(h)
            }
        }
        if choices.len() < 2 {
            continue;
        }
        let mut shortlist = vec![];
        for (i, mut options) in choices.into_iter().take(16) {
            options.sort_by(|a, b| {
                let rank = |h: &Hit| {
                    wires[i].6[h.key.1].0 + if h.key.1 == net.sel[i] { 0. } else { pitch }
                };
                rank(a).total_cmp(&rank(b))
            });
            shortlist.extend(options.into_iter().take(3))
        }
        let mut best = None;
        let mut gain = f64::NEG_INFINITY;
        for (ix, &a) in shortlist.iter().enumerate() {
            for &b in &shortlist[ix + 1..] {
                if a.key.0 == b.key.0 || trials >= 40000 {
                    continue;
                }
                if !seen.insert((a.key, b.key, net.trunk(&[a, b]).first().map(|x| x.0))) {
                    continue;
                }
                trials += 1;
                if let Some((score, keys)) = net.exchange(&[a, b]) {
                    if score > gain {
                        gain = score;
                        best = Some((vec![a, b], keys))
                    }
                }
            }
        }
        let Some((mut group, mut keys)) = best else {
            continue;
        };
        while group.len() < 8 && trials < 40000 {
            let mut add = None;
            let mut top = gain;
            for &h in &shortlist {
                if trials >= 40000 {
                    break;
                }
                if group.iter().any(|x| x.key.0 == h.key.0) {
                    continue;
                }
                let mut candidate = group.clone();
                candidate.push(h);
                trials += 1;
                if let Some((score, k)) = net.exchange(&candidate) {
                    if score > top + EPS || (score >= top && k.len() >= keys.len() && add.is_none())
                    {
                        top = score;
                        add = Some((h, k))
                    }
                }
            }
            if let Some((h, k)) = add {
                group.push(h);
                keys = k;
                gain = top
            } else {
                break;
            }
        }
        changed += net.install(&group);
        let start = group[0];
        let axis = unit(sub(
            step(net.path(start), start, 2).unwrap().1,
            step(net.path(start), start, 0).unwrap().1,
        ));
        group.sort_by(|a, b| {
            side(axis, ordered(&wires[a.key.0], axis).0)
                .total_cmp(&side(axis, ordered(&wires[b.key.0], axis).0))
        });
        locked.extend(group.iter().map(|h| h.key.0));
        plan.push((group.iter().map(|h| wires[h.key.0].0).collect(), keys));
    }
    let overloaded = net
        .forecast
        .iter()
        .filter(|(g, x)| **x > net.cap[**g] + EPS)
        .count();
    let stats = [
        ("forecast_gates28", net.forecast.len()),
        ("forecast_busy28", overloaded),
        ("corridors28", corridors),
        ("joint_trials28", trials),
        ("buses28", plan.len()),
        ("bus_members28", locked.len()),
        ("reranked28", changed),
    ]
    .into_iter()
    .map(|(k, v)| (k.to_string(), v))
    .collect();
    Ok((net.sel, plan, stats))
}

// Plan is kept only until the end of commit. Coordinates guard against
// edges being recycled by local retriangulation around a newly inserted via.
type Signatures = Vec<(Vec<i64>, usize, Vec<(usize, P)>)>;
#[pyfunction]
pub fn signature28(plan: Plan, width: usize, centres: BTreeMap<usize, P>) -> PyResult<Signatures> {
    let mut out = vec![];
    if width == 0 {
        return Err(PyValueError::new_err("empty map"));
    }
    for (ws, keys) in plan {
        if keys.is_empty() {
            continue;
        }
        let layer = keys[0] / width;
        let mut run = vec![];
        for k in keys {
            if k / width != layer {
                return Err(PyValueError::new_err("mixed layers"));
            }
            run.push((
                k % width,
                *centres
                    .get(&k)
                    .ok_or_else(|| PyValueError::new_err("missing gate"))?,
            ));
        }
        out.push((ws, layer, run))
    }
    Ok(out)
}
#[pyfunction]
pub fn retains28(path: Vec<(usize, P, bool)>, required: Vec<(usize, P)>) -> bool {
    !required.is_empty()
        && path.windows(required.len()).any(|s| {
            let same =
                |(a, b): (&Step, &(usize, P))| a.2 && a.0 == b.0 && norm(sub(a.1, b.1)) < EPS;
            s.iter().zip(&required).all(same) || s.iter().rev().zip(&required).all(same)
        })
}
#[pyfunction]
pub fn bus_audit28(buses: Signatures, paths: Vec<(i64, usize, Vec<Step>)>) -> Stats {
    let actual: BTreeMap<_, _> = paths.into_iter().map(|(id, l, p)| (id, (l, p))).collect();
    let (mut full, mut members, mut together) = (0, 0, 0);
    for (ids, l, keys) in buses {
        let n = ids
            .iter()
            .filter(|id| {
                actual
                    .get(id)
                    .is_some_and(|(layer, p)| *layer == l && retains28(p.clone(), keys.clone()))
            })
            .count();
        full += usize::from(n == ids.len() && n >= 2);
        members += n;
        together += usize::from(n >= 2);
    }
    [
        ("full_buses28", full),
        ("shared_buses28", together),
        ("members_kept28", members),
    ]
    .into_iter()
    .map(|(k, v)| (k.to_string(), v))
    .collect()
}
// A live change in topology or occupancy cancels the guidance. Even on
// an intact trunk, a better live geometry can outweigh the preference.
pub(crate) fn preference(
    path: Vec<Step>,
    signature: Vec<(usize, P)>,
    occupancy: impl Iterator<Item = (f64, f64)>,
    weight: f64,
) -> f64 {
    if signature.len() < 3 || !retains28(path, signature.clone()) {
        return 0.;
    }
    if !occupancy
        .into_iter()
        .all(|(cap, used)| used + weight <= cap + EPS)
    {
        return 0.;
    }
    0.08 * norm(sub(signature.last().unwrap().1, signature[0].1))
}
#[cfg(test)]
mod tests {
    use super::*;
    fn path(base: usize, y: f64) -> Path {
        (
            0.,
            (0..4)
                .map(|k| (base + k, (k as f64 * 3., y), true))
                .collect(),
        )
    }
    fn pair() -> Vec<Wire> {
        let mut shared = path(0, 0.);
        shared.0 = 0.4;
        let mut rev = shared.clone();
        rev.1.reverse();
        vec![
            (
                7,
                1,
                1.,
                (0., -1.),
                (9., -1.),
                0,
                vec![path(4, -1.), shared],
            ),
            (8, 2, 1., (9., 1.), (0., 1.), 0, vec![path(8, 1.), rev]),
        ]
    }
    fn solve(w: Vec<Wire>) -> (Vec<usize>, Plan, Stats) {
        plan28(w, vec![2.; 16], vec![0.; 16], vec![], 0.4, 5.).unwrap()
    }
    #[test]
    fn coordinated_exchange() {
        let a = solve(pair());
        assert_eq!(a, solve(pair()));
        assert_eq!(a.0, vec![1, 1]);
        assert_eq!(a.1[0].1, vec![0, 1, 2, 3]);
        assert_eq!(a.2["reranked28"], 2)
    }
    #[test]
    fn no_extra_load() {
        let mut w = pair();
        w[1].2 = 1.1;
        assert!(solve(w).1.is_empty());
        let mut held = vec![0.; 16];
        held[2] = 1.;
        assert!(plan28(pair(), vec![2.; 16], held, vec![], 0.4, 5.)
            .unwrap()
            .1
            .is_empty())
    }
    #[test]
    fn no_inversion_or_crossing() {
        let mut w = pair();
        w[1].3 .1 = -1.5;
        assert!(solve(w).1.is_empty());
        assert!(plan28(
            pair(),
            vec![2.; 16],
            vec![0.; 16],
            vec![((0, 1), (1, 1), 1.)],
            0.4,
            5.
        )
        .unwrap()
        .1
        .is_empty())
    }
    #[test]
    fn isolated_or_terminal() {
        let mut w = pair();
        w[1].6[1] = path(12, 0.);
        assert!(solve(w).1.is_empty());
        let mut w = pair();
        w[0].6[1].1[1].2 = false;
        assert!(solve(w).1.is_empty());
        let mut w = pair();
        w[1].1 = 1;
        assert!(solve(w).1.is_empty());
        let mut w = pair();
        w[0].6[1].1.truncate(1);
        assert!(solve(w).1.is_empty())
    }
    #[test]
    fn audit_handles_reversed_and_reused_gates() {
        let mut p = path(0, 0.).1;
        let keys = p.iter().map(|x| (x.0, x.1)).collect::<Vec<_>>();
        p.reverse();
        assert!(retains28(p.clone(), keys.clone()));
        p[1].1 .0 += 0.1;
        assert!(!retains28(p, keys))
    }
    #[test]
    fn guidance_yields_to_congestion() {
        let p = path(0, 0.).1;
        let keys = p.iter().map(|r| (r.0, r.1)).collect::<Vec<_>>();
        assert!(preference(p.clone(), keys.clone(), [(2., 1.)].into_iter(), 1.) > 0.);
        assert_eq!(preference(p, keys, [(2., 2.)].into_iter(), 1.), 0.);
    }
    #[test]
    fn multi_lane() {
        let mut w = pair();
        w.push((
            9,
            3,
            1.,
            (0., 2.),
            (9., 2.),
            0,
            vec![path(12, 2.), path(0, 0.)],
        ));
        let out = plan28(w, vec![3.; 16], vec![0.; 16], vec![], 0.4, 5.).unwrap();
        assert_eq!(out.1[0].0.len(), 3)
    }
}
