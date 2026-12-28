//! Local push-and-shove of an existing drawing. Coordinates in mm.
//! The search borrows a small window. The caller owns all copper, rollback,
//! the local retriangulation and the final, independent electrical checks.
use pyo3::{exceptions::PyValueError, prelude::*};
use std::collections::{BTreeMap, BTreeSet};
type P = (f64, f64);
type Rect = (f64, f64, f64, f64);
type Poly = Vec<P>;
type Input = (i64, i64, usize, f64, Poly, bool); // wire, net, layer, full width, path, movable
type Shape = (i64, usize, f64, Poly); // fixed net, layer, extra clearance, closed boundary
type Output = (String, f64, Vec<(i64, Poly)>);
const E: f64 = 1e-8;
const MAX_LINES: usize = 8;
const MAX_TRIALS: usize = 32;
fn add(a: P, b: P) -> P {
    (a.0 + b.0, a.1 + b.1)
}
fn sub(a: P, b: P) -> P {
    (a.0 - b.0, a.1 - b.1)
}
fn mul(a: P, f: f64) -> P {
    (a.0 * f, a.1 * f)
}
fn dot(a: P, b: P) -> f64 {
    a.0 * b.0 + a.1 * b.1
}
fn cross(a: P, b: P) -> f64 {
    a.0 * b.1 - a.1 * b.0
}
fn n(a: P) -> f64 {
    a.0.hypot(a.1)
}
fn dist(a: P, b: P) -> f64 {
    n(sub(a, b))
}
fn unit(a: P) -> P {
    mul(a, 1. / n(a).max(E))
}
fn perp(a: P) -> P {
    (-a.1, a.0)
}
fn valid(a: P) -> bool {
    a.0.is_finite() && a.1.is_finite()
}
fn lerp(a: P, b: P, t: f64) -> P {
    add(a, mul(sub(b, a), t))
}
pub(crate) fn foot(p: P, a: P, b: P) -> P {
    let ab = sub(b, a);
    lerp(
        a,
        b,
        (dot(sub(p, a), ab) / dot(ab, ab).max(E * E)).clamp(0., 1.),
    )
}
fn bounds(p: &[P]) -> Rect {
    p.iter().fold(
        (
            f64::INFINITY,
            f64::INFINITY,
            f64::NEG_INFINITY,
            f64::NEG_INFINITY,
        ),
        |(x, y, r, t), &a| (x.min(a.0), y.min(a.1), r.max(a.0), t.max(a.1)),
    )
}
fn near(a: Rect, b: Rect, d: f64) -> bool {
    a.0 <= b.2 + d && a.2 + d >= b.0 && a.1 <= b.3 + d && a.3 + d >= b.1
}
fn inside(a: P, b: Rect) -> bool {
    a.0 >= b.0 && a.1 >= b.1 && a.0 <= b.2 && a.1 <= b.3
}
// Both nearest points. For parallel overlap use its midpoint, not an
// arbitrary endpoint (which could be the pad that must remain stationary).
fn closest(a: P, b: P, c: P, d: P) -> (P, P) {
    let u = sub(b, a);
    let v = sub(d, c);
    let z = cross(u, v);
    if z.abs() > 1e-12 {
        let s = cross(sub(c, a), v) / z;
        let t = cross(sub(c, a), u) / z;
        if (0.0..=1.).contains(&s) && (0.0..=1.).contains(&t) {
            let p = lerp(a, b, s);
            return (p, p);
        }
    } else if n(u) > E {
        let axis = unit(u);
        let (i, j) = (dot(sub(c, a), axis), dot(sub(d, a), axis));
        let (lo, hi) = (0f64.max(i.min(j)), n(u).min(i.max(j)));
        if hi > lo {
            let x = add(a, mul(axis, (hi + lo) * 0.5));
            return (x, foot(x, c, d));
        }
    }
    [
        (a, foot(a, c, d)),
        (b, foot(b, c, d)),
        (foot(c, a, b), c),
        (foot(d, a, b), d),
    ]
    .into_iter()
    .min_by(|(x, y), (l, r)| dist(*x, *y).total_cmp(&dist(*l, *r)))
    .unwrap()
}
fn clash(a: &[P], b: &[P], gap: f64) -> Option<(P, P, f64)> {
    if !near(bounds(a), bounds(b), gap) {
        return None;
    }
    let mut out = None;
    let mut best = gap - E;
    for p in a.windows(2) {
        let bb = bounds(p);
        for q in b.windows(2) {
            if !near(bb, bounds(q), best) {
                continue;
            }
            let (u, v) = closest(p[0], p[1], q[0], q[1]);
            let d = dist(u, v);
            if d < best {
                out = Some((u, v, d));
                best = d;
                if d < E {
                    return out;
                }
            }
        }
    }
    out
}
fn length(p: &[P]) -> f64 {
    p.windows(2).map(|ab| dist(ab[0], ab[1])).sum()
}
fn simple(line: &[P]) -> bool {
    for (i, p) in line.windows(2).enumerate() {
        if dist(p[0], p[1]) < E {
            return false;
        }
        if i > 0 && dot(unit(sub(p[1], p[0])), unit(sub(p[0], line[i - 1]))) < -0.995 {
            return false;
        }
        for q in line.windows(2).skip(i + 2) {
            if !near(bounds(p), bounds(q), E) {
                continue;
            }
            let (a, b) = closest(p[0], p[1], q[0], q[1]);
            if dist(a, b) < E {
                return false;
            }
        }
    }
    true
}
fn locate(line: &[P], x: P) -> (f64, P) {
    let (mut at, mut best, mut axis, mut offset) = (0., f64::INFINITY, (0., 0.), 0.);
    for p in line.windows(2) {
        let v = foot(x, p[0], p[1]);
        let d = dist(v, x);
        if d < best {
            best = d;
            at = offset + dist(p[0], v);
            axis = unit(sub(p[1], p[0]))
        }
        offset += dist(p[0], p[1])
    }
    (at, axis)
}
fn unique_push(out: &mut Poly, p: P) {
    if out.last().is_none_or(|&x| dist(p, x) > E) {
        out.push(p)
    }
}
// A translation with two straight shoulders in arclength. Exact endpoints
// and the portions outside the window stay fixed, even on bent polylines.
pub(crate) fn deform(p: &[P], x: P, delta: P, reach: f64, area: Rect) -> Option<Poly> {
    let (at, _) = locate(p, x);
    let total = length(p);
    let mag = n(delta);
    let ramp = mag.max(0.02);
    if at.min(total - at) < ramp + E {
        return None;
    }
    let mut room = reach;
    for _ in 0..5 {
        let lo = (at - room).max(ramp);
        let hi = (at + room).min(total - ramp);
        let knots = [lo - ramp, lo, hi, hi + ramp];
        let mut out = vec![p[0]];
        let mut start = 0.;
        let mut ok = true;
        for w in p.windows(2) {
            let l = dist(w[0], w[1]);
            if l < E {
                continue;
            }
            let end = start + l;
            for t in knots
                .into_iter()
                .filter(|&s| s > start + E && s < end - E)
                .chain([end])
            {
                let was = if t == end {
                    w[1]
                } else {
                    lerp(w[0], w[1], (t - start) / l)
                };
                let part = ((t - knots[0]).min(knots[3] - t) / ramp).clamp(0., 1.);
                let next = if part < E || t >= total - E {
                    was
                } else {
                    add(was, mul(delta, part))
                };
                if t > knots[0] + E
                    && t < knots[3] - E
                    && (!inside(was, area) || !inside(next, area))
                {
                    ok = false
                }
                unique_push(&mut out, next)
            }
            start = end
        }
        if ok && simple(&out) {
            return Some(out);
        }
        room *= 0.5;
    }
    None
}
struct Track {
    id: i64,
    net: i64,
    layer: usize,
    width: f64,
    path: Poly,
    mobile: bool,
    bb: Rect,
}
struct Scene {
    tracks: Vec<Track>,
    obstacles: Vec<(Shape, Rect)>,
    area: Rect,
    clearance: f64,
    pitch: f64,
}
type Change = BTreeMap<usize, Poly>;
#[derive(Clone, Copy)]
struct Push {
    index: usize,
    centre: P,
    amount: f64,
    reach: f64,
}
impl Scene {
    fn fixed_ok(&self, i: usize, path: &[P]) -> bool {
        let a = &self.tracks[i];
        let bb = bounds(path);
        for ((net, li, clear, ring), b) in &self.obstacles {
            if *net == a.net || *li != a.layer {
                continue;
            }
            let gap = clear.max(self.clearance) + a.width * 0.5;
            if near(bb, *b, gap) && clash(path, ring, gap).is_some() {
                return false;
            }
        }
        true
    }
    // The free part of each gap absorbs the push first. Only the remaining
    // displacement propagates to the next neighbour. A common direction
    // prevents lane inversions. Reject a fixed obstruction or an unclosed chain.
    fn propagate(&self, seed: Push, axis: P) -> Option<Change> {
        let mut shifts = BTreeMap::from([(seed.index, seed)]);
        let mut changed = Change::new();
        let mut queue = std::collections::VecDeque::from([seed.index]);
        let mut iterations = 0;
        while let Some(i) = queue.pop_front() {
            iterations += 1;
            if iterations > MAX_LINES * 3 {
                return None;
            }
            let a = &self.tracks[i];
            let shift = shifts[&i];
            if !a.mobile || shift.amount > self.pitch * 3.0 {
                return None;
            }
            let path = deform(
                &a.path,
                shift.centre,
                mul(axis, shift.amount),
                shift.reach,
                self.area,
            )?;
            if !self.fixed_ok(i, &path) {
                return None;
            }
            let old_box = a.bb;
            let new_box = bounds(&path);
            for (j, b) in self.tracks.iter().enumerate() {
                if a.layer != b.layer || j == i {
                    continue;
                }
                let gap = (a.width + b.width) * 0.5 + self.clearance;
                if !near(old_box, b.bb, gap + shift.amount + 3. * self.pitch)
                    && !near(new_box, b.bb, gap + 3. * self.pitch)
                {
                    continue;
                }
                let other = changed.get(&j).unwrap_or(&b.path);
                let Some((x, y, space)) = clash(&path, other, gap) else {
                    // A large translation must not jump over a parallel neighbour.
                    if shift.amount > gap
                        && !changed.contains_key(&j)
                        && clash(&a.path, other, gap).is_none()
                    {
                        let steps = (shift.amount / (0.45 * gap)).ceil() as usize;
                        for k in 1..steps.min(12) {
                            let sweep = deform(
                                &a.path,
                                shift.centre,
                                mul(axis, shift.amount * k as f64 / steps as f64),
                                shift.reach,
                                self.area,
                            )?;
                            if clash(&sweep, other, gap).is_some() {
                                return None;
                            }
                        }
                    }
                    continue;
                };
                if a.net == b.net && clash(&a.path, &b.path, gap).is_some() {
                    continue;
                }
                if !b.mobile || j == seed.index {
                    return None;
                }
                let sign = dot(sub(y, x), axis);
                if sign < -E && space > E {
                    return None;
                }
                let previous = shifts.get(&j);
                let amount = previous.map_or(0., |s| s.amount) + gap - space + 0.008 * self.pitch;
                // The same minimum occurs at every point of a parallel run.
                // Anchor propagation at the projection of the driving centre, not the
                // first shoulder encountered during the segment scan.
                let projection = b
                    .path
                    .windows(2)
                    .map(|p| foot(shift.centre, p[0], p[1]))
                    .min_by(|u, v| dist(*u, shift.centre).total_cmp(&dist(*v, shift.centre)))?;
                let centre = previous.map_or(
                    if dist(projection, y) <= shift.reach + shift.amount + gap {
                        projection
                    } else {
                        y
                    },
                    |s| s.centre,
                );
                let expansion = previous.map_or(0., |s| dist(s.centre, y));
                let reach = (shift.reach + shift.amount + 0.12 * self.pitch)
                    .max(expansion + 0.3 * self.pitch);
                shifts.insert(
                    j,
                    Push {
                        index: j,
                        centre,
                        amount,
                        reach,
                    },
                );
                if shifts.len() > MAX_LINES {
                    return None;
                }
                if !queue.contains(&j) {
                    queue.push_back(j)
                }
            }
            changed.insert(i, path);
        }
        Some(changed)
    }
}

// Additional obstacles for a possible via move. The via is already
// proposed by the native regional search, including its connected legs.
type Via = (i64, P, f64, f64, Vec<usize>);
#[derive(Clone, Copy)]
struct Seed {
    index: usize,
    x: P,
    axis: P,
    d: f64,
    span: f64,
    priority: u8,
}
fn rank(a: &[P], b: &[P], pitch: f64) -> f64 {
    let sq: f64 = b
        .iter()
        .map(|&p| {
            a.windows(2)
                .map(|w| dist(p, foot(p, w[0], w[1])).powi(2))
                .fold(f64::INFINITY, f64::min)
        })
        .sum();
    sq / pitch
        + 0.25 * (length(b) - length(a)).max(0.)
        + 0.12 * pitch * b.len().saturating_sub(a.len()) as f64
}
#[pyfunction]
#[pyo3(signature=(lines,shapes,guide,window,net,width,clearance,pitch,layers,owners,via=None))]
pub fn shove29(
    lines: Vec<Input>,
    shapes: Vec<Shape>,
    guide: Poly,
    window: Rect,
    net: i64,
    width: f64,
    clearance: f64,
    pitch: f64,
    layers: Vec<usize>,
    owners: Vec<i64>,
    via: Option<Via>,
) -> PyResult<Vec<Output>> {
    let err = || PyValueError::new_err("invalid shove window or copper");
    if ![
        width, clearance, pitch, window.0, window.1, window.2, window.3,
    ]
    .iter()
    .all(|v| v.is_finite())
        || width <= 0.
        || clearance < 0.
        || pitch <= E
        || window.0 >= window.2
        || window.1 >= window.3
        || guide.len() < 2
        || guide.iter().any(|&p| !valid(p))
    {
        return Err(err());
    }
    let mut ids = BTreeSet::new();
    let mut tracks = vec![];
    for (id, net, layer, width, path, mobile) in lines {
        if !ids.insert(id)
            || width <= 0.
            || !width.is_finite()
            || path.len() < 2
            || path.iter().any(|&x| !valid(x))
        {
            return Err(err());
        }
        let bb = bounds(&path);
        tracks.push(Track {
            id,
            net,
            layer,
            width,
            mobile: mobile && path.len() <= 160,
            path,
            bb,
        })
    }
    tracks.sort_by_key(|t| t.id);
    let obstacles = shapes
        .into_iter()
        .map(|s| {
            let bb = bounds(&s.3);
            (s, bb)
        })
        .collect();
    let scene = Scene {
        tracks,
        obstacles,
        area: window,
        clearance,
        pitch,
    };
    let mut seeds = vec![];
    for (i, t) in scene.tracks.iter().enumerate() {
        if !t.mobile || t.net == net {
            continue;
        }
        if let Some((via_net, c, r, extra, ls)) = &via {
            if *via_net != t.net && ls.contains(&t.layer) {
                let q = t
                    .path
                    .windows(2)
                    .map(|p| foot(*c, p[0], p[1]))
                    .min_by(|a, b| dist(*a, *c).total_cmp(&dist(*b, *c)))
                    .unwrap();
                let gap = r + t.width / 2. + clearance.max(*extra);
                let d = gap - dist(q, *c);
                if d > 0. && dist(q, *c) > E {
                    seeds.push(Seed {
                        index: i,
                        x: q,
                        axis: unit(sub(q, *c)),
                        d,
                        span: gap,
                        priority: 0,
                    })
                }
            }
        }
        if !layers.contains(&t.layer) {
            continue;
        }
        let gap = (width + t.width) / 2. + clearance;
        let mut best = None;
        let mut best_score = f64::NEG_INFINITY;
        for a in t.path.windows(2) {
            if dist(a[0], a[1]) < E {
                continue;
            }
            let u = unit(sub(a[1], a[0]));
            for b in guide.windows(2) {
                let v = unit(sub(b[1], b[0]));
                if n(v) < E || !near(bounds(a), bounds(b), gap + pitch * 0.3) {
                    continue;
                }
                let (x, y) = closest(a[0], a[1], b[0], b[1]);
                let free = dist(x, y);
                if !inside(x, window) || free > gap + pitch * 0.25 {
                    continue;
                }
                let parallel = dot(u, v).abs();
                let mut axis = perp(u);
                if dot(axis, sub(x, y)) < 0. {
                    axis = mul(axis, -1.)
                }
                let run = if parallel > 0.85 {
                    dist(b[0], b[1]) * 0.5
                } else {
                    pitch
                };
                let span = run.max(1.25 * pitch);
                let score = parallel * gap + span.min(pitch * 5.) * 0.01 - free;
                if score > best_score {
                    best_score = score;
                    best = Some(Seed {
                        index: i,
                        x,
                        axis,
                        d: (gap - free).max(0.12 * pitch),
                        span,
                        priority: if owners.contains(&t.id) { 1 } else { 2 },
                    });
                }
            }
        }
        if let Some(seed) = best {
            seeds.push(seed)
        }
    }
    seeds.sort_by(|a, b| {
        a.priority
            .cmp(&b.priority)
            .then_with(|| b.d.total_cmp(&a.d))
            .then(a.index.cmp(&b.index))
    });
    let mut out = Vec::new();
    let mut trials = 0;
    for seed in seeds {
        if trials >= MAX_TRIALS {
            break;
        }
        for (side, extra) in [(1., 0.03), (1., 0.45), (-1., 0.04), (-1., 0.55)] {
            if trials >= MAX_TRIALS {
                break;
            }
            trials += 1;
            let q = Push {
                index: seed.index,
                centre: seed.x,
                amount: seed.d + extra * pitch,
                reach: seed.span,
            };
            let Some(set) = scene.propagate(q, mul(seed.axis, side)) else {
                continue;
            };
            if let Some((vn, c, r, cl, ls)) = &via {
                if set.iter().any(|(&k, l)| {
                    let t = &scene.tracks[k];
                    t.net != *vn
                        && ls.contains(&t.layer)
                        && l.windows(2).any(|s| {
                            dist(*c, foot(*c, s[0], s[1]))
                                < r + t.width * 0.5 + clearance.max(*cl) - E
                        })
                }) {
                    continue;
                }
            }
            let stage = if via.is_some() {
                3
            } else if set.len() > 1 {
                2
            } else if q.amount <= pitch * 0.5 {
                0
            } else {
                1
            };
            let mut cost = 0.;
            let mut patch = vec![];
            for (k, l) in set {
                let a = &scene.tracks[k];
                cost += rank(&a.path, &l, pitch);
                patch.push((a.id, l))
            }
            out.push((stage, cost, patch))
        }
    }
    out.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.total_cmp(&b.1)));
    let mut answer = vec![];
    let mut per = [0; 4];
    for (stage, cost, lines) in out {
        if per[stage] >= 2 {
            continue;
        }
        let name = ["compact", "lateral", "cascade", "via_bus"][stage];
        answer.push((name.to_string(), cost, lines));
        per[stage] += 1;
    }
    Ok(answer)
}

#[cfg(test)]
mod tests {
    use super::*;
    fn lane(id: i64, y: f64, free: bool) -> Input {
        (id, id, 0, 0.2, vec![(0., y), (20., y)], free)
    }
    fn options(lines: Vec<Input>) -> Vec<Output> {
        shove29(
            lines,
            vec![],
            vec![(8., 5.), (12., 5.)],
            (3., 2., 17., 8.),
            0,
            0.2,
            0.2,
            0.4,
            vec![0],
            vec![1],
            None,
        )
        .unwrap()
    }
    #[test]
    fn take_up_spare_only() {
        let o = options(vec![lane(1, 5.33, true), lane(2, 5.9, true)]);
        assert_eq!(o[0].0, "compact");
        assert_eq!(o[0].2.len(), 1);
    }
    #[test]
    fn shoulders_and_terminals() {
        let o = options(vec![lane(1, 5.1, true)]);
        assert_eq!(o[0].0, "lateral");
        let p = &o[0].2[0].1;
        assert_eq!(p[0], (0., 5.1));
        assert_eq!(p.last(), Some(&(20., 5.1)));
        assert!(p.iter().any(|x| x.1 > 5.4));
        assert!(simple(p))
    }
    #[test]
    fn propagate_remaining_only() {
        let input = vec![lane(1, 5.1, true), lane(2, 5.54, true), lane(3, 5.99, true)];
        let o = options(input.clone());
        assert_eq!(o, options(input.into_iter().rev().collect()));
        let p = &o
            .iter()
            .find(|x| x.0 == "cascade" && x.2.len() == 3)
            .unwrap()
            .2;
        assert!(clash(&p[0].1, &p[1].1, 0.4).is_none());
        assert!(clash(&p[1].1, &p[2].1, 0.4).is_none());
        assert!(bounds(&p[2].1).3 - 5.99 < bounds(&p[0].1).3 - 5.1)
    }
    #[test]
    fn stopped_by_fixed_material() {
        let o = options(vec![
            lane(1, 5.1, true),
            lane(2, 5.54, false),
            lane(3, 4.65, false),
        ]);
        assert!(o.is_empty());
        assert!(options(vec![lane(1, 5.1, false)]).is_empty())
    }
    #[test]
    fn via_with_neighbour_on_other_layer() {
        let mut b = lane(3, 5.35, true);
        b.2 = 1;
        let o = shove29(
            vec![b],
            vec![],
            vec![(8., 1.), (12., 1.)],
            (3., 2., 17., 8.),
            0,
            0.2,
            0.2,
            0.4,
            vec![0],
            vec![],
            Some((9, (10., 5.), 0.3, 0.2, vec![0, 1])),
        )
        .unwrap();
        assert_eq!(o[0].0, "via_bus");
        assert!(bounds(&o[0].2[0].1).3 > 5.6)
    }
    #[test]
    fn protected_layer_and_anchor() {
        let mut b = lane(1, 5.1, true);
        b.2 = 1;
        assert!(options(vec![b]).is_empty());
        assert!(deform(
            &[(0., 0.), (10., 0.)],
            (0., 0.),
            (0., 0.2),
            1.,
            (-1., -1., 11., 1.)
        )
        .is_none())
    }
    #[test]
    fn finite_input() {
        assert!(shove29(
            vec![lane(1, 4., true)],
            vec![],
            vec![(0., 0.), (f64::NAN, 0.)],
            (0., 0., 2., 2.),
            0,
            0.2,
            0.2,
            0.4,
            vec![0],
            vec![],
            None
        )
        .is_err())
    }
}
