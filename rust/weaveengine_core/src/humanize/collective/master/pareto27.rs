//! Modelo 27. All geometric objectives are preferences, never DRC overrides.
use super::*;
pub(super) fn field(mode: u8) -> bool {
    matches!(mode, 27 | 72 | 73)
}
pub(super) fn regional(mode: u8) -> bool {
    matches!(mode, 27 | 73)
}
// Project onto the common bisector, avoiding dependence on trace direction.
pub(super) fn affinity(a: Leg, b: Leg, ideal: f64) -> f64 {
    let c = dot(a.axis, b.axis);
    let axis = unit(add(a.axis, mul(b.axis, if c < 0. { -1. } else { 1. })));
    let (s, e) = interval(a, axis);
    let (x, y) = interval(b, axis);
    let span = (e.min(y) - s.max(x)).max(0.);
    if span == 0. {
        return 0.;
    }
    let at = |l: Leg, t: f64| add(l.a, mul(l.axis, (t - dot(l.a, axis)) / dot(l.axis, axis)));
    let mut weight = 0.;
    for fraction in [0.125, 0.375, 0.625, 0.875] {
        let t = s.max(x) + fraction * span;
        let distance = dist(at(a, t), at(b, t));
        let sigma = (1.5 * ideal).max(0.65);
        weight += (-((distance - ideal) / sigma).powi(2)).exp();
    }
    0.25 * span * c.powi(4) * weight
}
// Broad phase is a spatial acceleration only. Smoothly fade far pairs.
pub(super) fn total(ts: &[TraceInput], gap: f64) -> f64 {
    let mut runs: Vec<_> = ts
        .iter()
        .enumerate()
        .flat_map(|(i, t)| trace_legs(i, t))
        .collect();
    runs.sort_by(|a, b| {
        ts[a.trace]
            .1
            .cmp(&ts[b.trace].1)
            .then_with(|| a.a.0.min(a.b.0).total_cmp(&b.a.0.min(b.b.0)))
    });
    let mut sum = 0.;
    let range = 6. + 3. * (gap + ts.iter().map(|t| t.3).fold(0., f64::max));
    for (i, &a) in runs.iter().enumerate() {
        let t = &ts[a.trace];
        for &b in &runs[i + 1..] {
            let other = &ts[b.trace];
            let dx = b.a.0.min(b.b.0) - a.a.0.max(a.b.0);
            if other.1 != t.1 || dx >= range {
                break;
            }
            if t.2 == other.2 {
                continue;
            }
            let dy = (a.a.1.min(a.b.1) - b.a.1.max(b.b.1)).max(b.a.1.min(b.b.1) - a.a.1.max(a.b.1));
            let taper = (range - dx.max(dy)).clamp(0., 1.);
            if taper > 0. {
                sum += taper * affinity(a, b, (t.3 + other.3) * 0.5 + gap + 0.22)
            }
        }
    }
    sum
}
#[derive(Clone, Copy, Debug, PartialEq)]
pub(super) enum Zone {
    Escape,
    Tight,
    Open,
}
pub(super) fn zone(row: &[(Leg, f64)], ts: &[TraceInput], free: f64, gap: f64) -> Zone {
    if row.iter().any(|(l, _)| {
        let t = &ts[l.trace];
        (t.7 .0.is_some() && dist(t.6[0], l.a) < 2.5)
            || (t.7 .1.is_some() && dist(*t.6.last().unwrap(), l.b) < 2.5)
    }) {
        Zone::Escape
    } else if free < gap * 1.6 + 0.08 {
        Zone::Tight
    } else {
        Zone::Open
    }
}
impl Zone {
    pub(super) fn weights(self) -> (f64, f64, f64, f64) {
        // parallel attraction, pitch, existing path quality, displacement
        match self {
            Self::Escape => (0.45, 0.38, 1.55, 0.55),
            Self::Tight => (0.6, 0.9, 1.2, 0.8),
            Self::Open => (1.5, 0.85, 0.8, 0.07),
        }
    }
}
pub(super) struct Memory {
    pub mode: u8,
    pub gap: f64,
    pub initial_field: f64,
    pub peak: f64,
    pub acute: usize,
    pub bends: f64,
    pub spacing: f64,
    pub aligned: usize,
    pub veto: usize,
    pub examined: usize,
    pub frontier: usize,
}
impl Memory {
    pub(super) fn new(mode: u8, ts: &[TraceInput], base: &Metrics, gap: f64, pairs: usize) -> Self {
        Self {
            mode,
            gap,
            initial_field: if field(mode) { total(ts, gap) } else { 0. },
            peak: base.11,
            acute: base.4,
            bends: base.1,
            spacing: base.10.unwrap_or(0.),
            aligned: pairs,
            veto: 0,
            examined: 0,
            frontier: 0,
        }
    }
    pub(super) fn permits(&self, m: &Metrics, pairs: usize) -> bool {
        self.mode == 26
            || (m.11 + EPS >= 0.999 * self.peak
                && m.1 <= self.bends + 0.005 + EPS
                && m.10.unwrap_or(0.) <= self.spacing * 1.02 + 0.002
                && pairs >= self.aligned)
    }
    pub(super) fn record(&mut self, m: &Metrics, pairs: usize) {
        self.peak = self.peak.max(m.11);
        self.acute = self.acute.min(m.4);
        self.bends = self.bends.min(m.1);
        self.spacing = self.spacing.min(m.10.unwrap_or(0.));
        self.aligned = self.aligned.max(pairs);
    }
}
// Pareto archive of atomic regional alternatives. Store only group indices,
// not clones of the board. All objectives minimized, including negative gains.
type Vector = [f64; 7];
fn dominates(a: &Vector, b: &Vector) -> bool {
    a.iter().zip(b).all(|(x, y)| *x <= *y + 1e-10) && a.iter().zip(b).any(|(x, y)| *x + 1e-10 < *y)
}
struct Alternative {
    ids: Vec<usize>,
    v: Vector,
    rank: f64,
}
fn insert(archive: &mut Vec<Alternative>, c: Alternative) {
    if archive
        .iter()
        .any(|k| dominates(&k.v, &c.v) || k.ids == c.ids)
    {
        return;
    }
    archive.retain(|k| !dominates(&c.v, &k.v));
    archive.push(c);
    archive.sort_by(|a, b| a.rank.total_cmp(&b.rank));
    archive.truncate(8);
}
fn clone_group(g: &Group) -> Group {
    Group {
        lines: g.lines.clone(),
        holes: g.holes.clone(),
    }
}
impl Guard<'_, '_> {
    pub(super) fn assess(&self, ts: &[TraceInput], m: &Metrics, pairs: usize) -> (f64, Vector) {
        let b = &self.base;
        let roughness = rough_sum(ts);
        let rel = |x: f64, y: f64| (x - y) / y.max(0.01);
        let v = [
            -(m.11 - b.11) / b.11.max(1.),
            rel(m.1, b.1),
            rel(roughness, self.initial)
                + if self.memory.mode == 27 {
                    0.025 * (m.4 as f64 - b.4 as f64)
                } else {
                    0.
                },
            rel(m.10.unwrap_or(0.), b.10.unwrap_or(0.)),
            -(pairs as f64 - self.pairs as f64) / self.pairs.max(1) as f64,
            rel(m.8, b.8),
            if field(self.memory.mode) {
                -(total(ts, self.memory.gap) - self.memory.initial_field)
                    / self.memory.initial_field.max(1.)
            } else {
                0.
            },
        ];
        let score = if field(self.memory.mode) {
            0.12 * v[0]
                + 0.18 * v[1]
                + 0.12 * v[2]
                + 0.15 * v[3]
                + 0.15 * v[4]
                + 0.05 * v[5]
                + 0.23 * v[6]
        } else {
            energy(m, pairs, b, self.pairs, roughness, self.initial)
        };
        (score, v)
    }
    // Compare alternative subsets on the same original drawing. A rejected
    // transaction is split by accept, never committed from the archive directly.
    pub(super) fn choose(
        &mut self,
        ts: &mut [TraceInput],
        vs: &mut [Via],
        gs: &[Group],
    ) -> PyResult<usize> {
        if self.memory.mode != 27 || gs.len() < 2 {
            return self.accept(ts, vs, gs, 3);
        }
        let mut archive = vec![];
        let n = gs.len();
        let all: Vec<_> = (0..n).collect();
        let mut sets = vec![all.clone()];
        // Screen independent groups against the same geometry. Preserve
        // indivisible via/trace transactions, then remeasure each combination.
        let mut efficient = vec![];
        let mut parallel = vec![];
        let mut short = vec![];
        let mut even = vec![];
        let mut smooth = vec![];
        let mut attractive = vec![];
        let mut corners = vec![];
        let current = metrics(ts, vs);
        let (_, now) = self.assess(ts, &current, self.current);
        let mut next = ts.to_vec();
        let mut holes = vs.to_vec();
        for (i, g) in gs.iter().take(128).enumerate() {
            if !self.ready.call0()?.is_truthy()? {
                break;
            }
            for (j, p) in &g.lines {
                next[*j].6 = p.clone()
            }
            for &(j, p) in &g.holes {
                holes[j].2 = p
            }
            let m = metrics(&next, &holes);
            let pairs = if g.holes.is_empty() {
                self.current
            } else {
                count(&holes)
            };
            self.memory.examined += 1;
            if self.eligible(&m, pairs) {
                let (score, v) = self.assess(&next, &m, pairs);
                if score + 1e-8 < self.score {
                    efficient.push(i);
                    if v[0] <= now[0] + 1e-9 {
                        parallel.push(i)
                    }
                    if v[5] <= now[5] + 1e-9 {
                        short.push(i)
                    }
                    if v[3] <= now[3] + 1e-9 {
                        even.push(i)
                    }
                    if v[1] <= now[1] + 1e-9 && v[2] <= now[2] + 1e-9 {
                        smooth.push(i)
                    }
                    if v[6] <= now[6] + 1e-9 {
                        attractive.push(i)
                    }
                    if m.4 < current.4 {
                        corners.push(i)
                    }
                }
            }
            for (j, _) in &g.lines {
                next[*j].6 = ts[*j].6.clone()
            }
            for &(j, _) in &g.holes {
                holes[j] = vs[j]
            }
        }
        sets.extend([
            efficient, parallel, short, even, smooth, attractive, corners,
        ]);
        let mut seen = HashSet::new();
        for ids in sets {
            if ids.is_empty() || !seen.insert(ids.clone()) || !self.ready.call0()?.is_truthy()? {
                continue;
            }
            let mut next = ts.to_vec();
            let mut holes = vs.to_vec();
            for &i in &ids {
                for (j, p) in &gs[i].lines {
                    next[*j].6 = p.clone()
                }
                for &(j, p) in &gs[i].holes {
                    holes[j].2 = p
                }
            }
            let m = metrics(&next, &holes);
            let pairs = count(&holes);
            self.memory.examined += 1;
            if !self.eligible(&m, pairs) {
                continue;
            }
            let (score, v) = self.assess(&next, &m, pairs);
            if score + 1e-8 < self.score {
                insert(
                    &mut archive,
                    Alternative {
                        ids,
                        v,
                        rank: score,
                    },
                )
            }
        }
        self.memory.frontier += archive.len();
        for a in archive {
            let subset: Vec<_> = a.ids.iter().map(|&i| clone_group(&gs[i])).collect();
            let accepted = self.accept(ts, vs, &subset, 0)?;
            if accepted > 0 {
                let rest: Vec<_> = gs
                    .iter()
                    .enumerate()
                    .filter(|(i, _)| a.ids.binary_search(i).is_err())
                    .map(|(_, g)| clone_group(g))
                    .collect();
                return Ok(accepted + self.accept(ts, vs, &rest, 2)?);
            }
        }
        self.accept(ts, vs, gs, 3)
    }
    pub(super) fn eligible(&self, m: &Metrics, pairs: usize) -> bool {
        m.4 <= self.base.4
            && (self.memory.mode != 27 || m.4 <= self.memory.acute)
            && m.6 <= self.base.6
            && m.0 <= self.base.0
            && m.1 <= self.base.1 + EPS
            && m.8 <= self.base.8 * 1.005
            && m.3 + 0.05 >= self.base.3
            && pairs >= self.current
            && m.11 + EPS >= self.base.11
            && self.memory.permits(m, pairs)
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    fn leg(y: f64) -> Leg {
        Leg {
            a: (0., y),
            b: (10., y),
            axis: (1., 0.),
            span: 10.,
            segment: 0,
            trace: 0,
        }
    }
    #[test]
    fn smooth_crossing() {
        let a = leg(0.);
        let s = |y| affinity(a, leg(y), 0.6);
        assert!(s(2.501) > 0. && s(2.499) > s(2.501) && s(0.6) > s(1.));
        assert!((s(2.499) - s(2.501)).abs() < 0.01);
    }
    #[test]
    fn pareto() {
        let mut a = vec![];
        for (i, y) in [1., 0.5, 2., 0.2].into_iter().enumerate() {
            insert(
                &mut a,
                Alternative {
                    ids: vec![i],
                    v: [y, if i == 3 { 2. } else { 1. }, 0., 0., 0., 0., 0.],
                    rank: y,
                },
            )
        }
        assert_eq!(a.len(), 2);
    }
    #[test]
    fn no_cumulative_loss() {
        let mut m = metrics(&[], &[]);
        m.11 = 1000.;
        let mut memo = Memory::new(71, &[], &m, 0.2, 12);
        m.11 = 999.1;
        assert!(memo.permits(&m, 12));
        memo.record(&m, 12);
        m.11 = 998.2;
        assert!(!memo.permits(&m, 12));
        assert!(!memo.permits(&m, 11));
    }
    #[test]
    fn priorities() {
        assert!(Zone::Open.weights().0 > Zone::Tight.weights().0);
        assert!(Zone::Escape.weights().2 > Zone::Open.weights().2)
    }
}
