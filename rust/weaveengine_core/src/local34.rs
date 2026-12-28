//! Local repair of already realized copper, before the checkpoint drops a root.
//! Topological paths and via sites are immutable here. Reuse the shove operator
//! for the interior of a piece, then ask the unmodified DRC about the WHOLE layer.
use crate::shove29::{deform, foot};
use pyo3::{prelude::*, types::PyDict};
use std::collections::{BTreeMap, BTreeSet};

type Wire = i64;
type Point = (f64, f64);
type Lines = BTreeMap<Wire, Vec<Point>>;
type Conflict = (String, Vec<Wire>, f64, f64, Point);
type Nets = BTreeMap<Wire, i64>;
type Widths = (f64, BTreeMap<i64, f64>);

// Deterministic work limits. The extra checks include rollback of rejected
// groups. No per-wire DRC, repeated solver, map rebuild, or persistent cache.
const FULL_CHECKS: usize = 3;
const MAX_EDITS: usize = 64;
const MAX_VERTICES: usize = 256;
const MAX_GROUP: usize = 5;
const EPS: f64 = 1e-9;

fn distance(a: Point, b: Point) -> f64 {
    (b.0 - a.0).hypot(b.1 - a.1)
}

fn closest(line: &[Point], at: Point) -> Option<Point> {
    line.windows(2)
        .map(|s| foot(at, s[0], s[1]))
        .min_by(|a, b| distance(at, *a).total_cmp(&distance(at, *b)))
}

fn step(issue: &Conflict, pitch: f64) -> Option<f64> {
    let (kind, wires, distance, required, at) = issue;
    if !matches!(
        (kind.as_str(), wires.len()),
        ("clearance", 1) | ("spacing", 2)
    ) || !(pitch.is_finite() && at.0.is_finite() && at.1.is_finite())
    {
        return None;
    }
    let deficit = required - distance;
    // A small extra clearance in mm protects against projection rounding.
    // A real collision, crossing or large deficit belongs to the rerouter.
    let shift = deficit + 0.0002_f64.min(0.001 * pitch);
    (pitch > 0. && deficit > 0. && shift <= (0.2 * pitch).min(0.08).min(0.5 * distance))
        .then_some(shift)
}

struct Layer<'a> {
    lines: &'a Lines,
    nets: &'a Nets,
    widths: &'a Widths,
    pitch: f64,
    terminals: BTreeMap<i64, Vec<Point>>,
}

impl<'a> Layer<'a> {
    fn new(lines: &'a Lines, nets: &'a Nets, widths: &'a Widths, pitch: f64) -> Self {
        let mut terminals = BTreeMap::<_, Vec<_>>::new();
        for (wire, line) in lines {
            if let (Some(&net), Some(&a), Some(&b)) = (nets.get(wire), line.first(), line.last()) {
                terminals.entry(net).or_default().extend([a, b]);
            }
        }
        Self {
            lines,
            nets,
            widths,
            pitch,
            terminals,
        }
    }

    fn bend(&self, w: Wire, issue: &Conflict, shift: f64, span: f64) -> Option<Vec<Point>> {
        let &net = self.nets.get(&w)?;
        let old = self.lines.get(&w)?;
        if !(2..=MAX_VERTICES).contains(&old.len())
            || net < 0
            || old.iter().any(|&(x, y)| !x.is_finite() || !y.is_finite())
        {
            return None;
        }
        let at = issue.4;
        // The spacing marker is halfway between the offending shapes.
        let here = closest(old, at)?;
        let r = distance(here, at);
        if !(r > EPS && (2. * r - issue.2).abs() <= 1e-6) {
            return None;
        }
        let offset = ((here.0 - at.0) * shift / r, (here.1 - at.1) * shift / r);
        let reach = (self.pitch * 3.).max(2. * issue.3).max(span).min(6.);
        let bound = reach + 2. * shift + 0.05;
        let area = (
            here.0 - bound,
            here.1 - bound,
            here.0 + bound,
            here.1 + bound,
        );
        let new = deform(old, here, offset, reach, area)?;
        if old.first() != new.first()
            || old.last() != new.last()
            || new.windows(3).any(|p| {
                let (a, b, c) = (p[0], p[1], p[2]);
                (b.0 - a.0) * (c.0 - b.0) + (b.1 - a.1) * (c.1 - b.1) < -1e-12
            })
        {
            return None;
        }
        // DRC ignores copper on its own net. Do not detach an existing branch
        // whose endpoint lands on the interior of this piece.
        let width = self.widths.1.get(&net).copied().unwrap_or(self.widths.0);
        for &point in self.terminals.get(&net)? {
            if distance(point, here) > bound + width
                || point == old[0]
                || point == old[old.len() - 1]
            {
                continue;
            }
            let before = distance(point, closest(old, point)?);
            if before <= width + EPS && distance(point, closest(&new, point)?) > before + EPS {
                return None;
            }
        }
        Some(new)
    }
}

#[derive(Default)]
struct Batch {
    lines: Lines,
    group: BTreeMap<Wire, Wire>,
    neighbours: BTreeSet<Wire>,
}

impl Batch {
    fn add(&mut self, group: Wire, w: Wire, path: Vec<Point>) {
        self.group.insert(w, group);
        self.lines.insert(w, path);
    }

    fn propose(&mut self, layer: &Layer, issue: &Conflict) {
        let Some(shift) = step(issue, layer.pitch) else {
            return;
        };
        if issue.1.iter().any(|w| self.lines.contains_key(w)) {
            return;
        }
        if let &[a, b] = issue.1.as_slice() {
            if let (Some(left), Some(right)) = (
                layer.bend(a, issue, shift * 0.5, 0.),
                layer.bend(b, issue, shift * 0.5, 0.),
            ) {
                self.add(a, a, left);
                self.add(a, b, right);
                return;
            }
        }
        // A pin can make one side immovable. Keep it anchored and let the
        // other piece shoulder the full correction when there is room.
        for &w in &issue.1 {
            if let Some(line) = layer.bend(w, issue, shift, 0.) {
                self.add(w, w, line);
                return;
            }
        }
    }

    fn push_neighbour(
        &mut self,
        layer: &Layer,
        issue: &Conflict,
        involved: &BTreeSet<Wire>,
    ) -> bool {
        let Some(shift) = step(issue, layer.pitch) else {
            return false;
        };
        let &[a, b] = issue.1.as_slice() else {
            return false;
        };
        let (group, moved, w) = match (self.group.get(&a), self.group.get(&b)) {
            (Some(&root), None) => (root, a, b),
            (None, Some(&root)) => (root, b, a),
            _ => return false,
        };
        if self.lines.len() >= MAX_EDITS
            || involved.contains(&w)
            || self.group.values().filter(|&&id| id == group).count() >= MAX_GROUP
        {
            return false;
        }
        // For two parallel segments the shortest-line marker may fall at
        // either end of the shifted span. Cover that span, not just the marker.
        let span = self.lines[&moved]
            .iter()
            .copied()
            .filter(|p| closest(&layer.lines[&moved], *p).is_some_and(|q| distance(q, *p) > EPS))
            .map(|p| distance(p, issue.4) + layer.pitch)
            .fold(0., f64::max);
        let Some(path) = layer.bend(w, issue, shift, span) else {
            return false;
        };
        self.add(group, w, path);
        self.neighbours.insert(w);
        true
    }
}

#[derive(Default)]
struct Counts {
    proposed: usize,
    checks: usize,
    resolved: usize,
    neighbours: usize,
}

fn identity(v: &Conflict) -> (&str, &[Wire], [u64; 4]) {
    (
        &v.0,
        &v.1,
        [
            v.2.to_bits(),
            v.3.to_bits(),
            v.4 .0.to_bits(),
            v.4 .1.to_bits(),
        ],
    )
}

fn repair<E>(
    layer: &Layer,
    before: &[Conflict],
    mut check: impl FnMut(&Lines) -> Result<Vec<Conflict>, E>,
) -> Result<(Lines, Counts), E> {
    let mut order: Vec<_> = before
        .iter()
        .filter(|v| step(v, layer.pitch).is_some())
        .collect();
    order.sort_by(|a, b| {
        (a.3 - a.2)
            .total_cmp(&(b.3 - b.2))
            .then_with(|| a.1.cmp(&b.1))
    });
    let mut batch = Batch::default();
    let mut counts = Counts::default();
    for issue in order.into_iter().take(256) {
        if batch.lines.len() + issue.1.len() > MAX_EDITS {
            break;
        }
        batch.propose(layer, issue);
    }
    counts.proposed = batch.lines.len();
    let involved: BTreeSet<_> = before.iter().flat_map(|v| v.1.iter().copied()).collect();
    for pass in 0..FULL_CHECKS {
        if batch.lines.is_empty() {
            break;
        }
        counts.checks += 1;
        let after = check(&batch.lines)?;
        let mut blocked = BTreeSet::new();
        let mut retry = false;
        // Unaffected violations must match the old ones exactly, including
        // multiplicity. No edited wire may still carry a violation.
        let mut untouched = BTreeMap::new();
        for issue in before {
            *untouched.entry(identity(issue)).or_insert(0usize) += 1;
        }
        for issue in &after {
            if issue.1.iter().any(|w| batch.lines.contains_key(w)) {
                if pass == 0 && batch.push_neighbour(layer, issue, &involved) {
                    retry = true;
                } else {
                    blocked.extend(issue.1.iter().filter_map(|w| batch.group.get(w)).copied());
                }
            } else if let Some(n) = untouched.get_mut(&identity(issue)).filter(|n| **n > 0) {
                *n -= 1;
            } else {
                return Ok((Lines::new(), counts));
            }
        }
        if blocked.is_empty() && !retry {
            if after.len() < before.len() {
                counts.resolved = before.len() - after.len();
                counts.neighbours = batch
                    .neighbours
                    .iter()
                    .filter(|w| batch.lines.contains_key(w))
                    .count();
                return Ok((batch.lines, counts));
            }
            break;
        }
        batch
            .lines
            .retain(|w, _| !blocked.contains(&batch.group[w]));
        batch.group.retain(|_, root| !blocked.contains(root));
    }
    Ok((Lines::new(), counts))
}

#[pyfunction]
pub fn local34(
    py: Python<'_>,
    lines: Lines,
    nets: Nets,
    widths: Widths,
    pitch: f64,
    before: Vec<Conflict>,
    check: Py<PyAny>,
    stats: &Bound<'_, PyDict>,
) -> PyResult<Lines> {
    if !pitch.is_finite() || pitch <= 0. || !before.iter().any(|v| step(v, pitch).is_some()) {
        return Ok(Lines::new());
    }
    let layer = Layer::new(&lines, &nets, &widths, pitch);
    let (patch, counts) = repair(&layer, &before, |updates| {
        check.call1(py, (updates,))?.extract::<Vec<Conflict>>(py)
    })?;
    for (name, n) in [
        ("local34_proposed", counts.proposed),
        ("local34_checks", counts.checks),
        ("local34_changed", patch.len()),
        ("local34_resolved", counts.resolved),
        ("local34_neighbours", counts.neighbours),
    ] {
        let old = stats
            .get_item(name)?
            .map(|v| v.extract::<usize>())
            .transpose()?
            .unwrap_or_default();
        stats.set_item(name, old.saturating_add(n))?;
    }
    Ok(patch)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn marker(w: Wire, y: f64) -> Conflict {
        ("clearance".into(), vec![w], 0.27, 0.3, (5., y - 0.135))
    }

    #[test]
    fn skips_crossings_hard_obstructions_and_malformed_markers() {
        let mut v = marker(1, 2.);
        assert!(step(&v, 0.4).is_some());
        assert!(step(&v, 0.1).is_none());
        v.0 = "crossing".into();
        assert!(step(&v, 0.4).is_none());
        v.0 = "clearance".into();
        v.2 = 0.;
        assert!(step(&v, 0.4).is_none());
        v.2 = 0.27;
        v.4 .0 = f64::NAN;
        assert!(step(&v, 0.4).is_none());
    }

    #[test]
    fn fixed_endpoints_are_not_movable_supports() {
        let lines = Lines::from([(1, vec![(5., 2.), (10., 2.)])]);
        let nets = Nets::from([(1, 1)]);
        let widths = (0.2, BTreeMap::new());
        let layer = Layer::new(&lines, &nets, &widths, 0.4);
        let (changed, stats) =
            repair::<()>(&layer, &[marker(1, 2.)], |_| panic!("no proposal expected")).unwrap();
        assert!(changed.is_empty());
        assert_eq!(stats.checks, 0);
    }

    #[test]
    fn cannot_trade_two_conflicts_for_an_unrelated_one() {
        let lines = Lines::from([
            (1, vec![(0., 2.), (10., 2.)]),
            (2, vec![(0., 5.), (10., 5.)]),
        ]);
        let nets = Nets::from([(1, 1), (2, 2)]);
        let widths = (0.2, BTreeMap::new());
        let layer = Layer::new(&lines, &nets, &widths, 0.4);
        let (changed, stats) = repair::<()>(&layer, &[marker(1, 2.), marker(2, 5.)], |trial| {
            assert_eq!(trial.len(), 2);
            Ok(vec![marker(3, 8.)])
        })
        .unwrap();
        assert!(changed.is_empty());
        assert_eq!(stats.resolved, 0);
    }

    #[test]
    fn deterministic_work_cap_and_exact_rollback_on_check_failure() {
        let lines: Lines = (0..100)
            .map(|i| (i, vec![(0., i as f64), (10., i as f64)]))
            .collect();
        let nets: Nets = (0..100).map(|i| (i, i)).collect();
        let widths = (0.2, BTreeMap::new());
        let layer = Layer::new(&lines, &nets, &widths, 0.4);
        let markers: Vec<_> = (0..100).map(|i| marker(i, i as f64)).collect();
        let (changed, stats) = repair::<()>(&layer, &markers, |trial| {
            assert_eq!(trial.len(), MAX_EDITS);
            Ok(markers[MAX_EDITS..].to_vec())
        })
        .unwrap();
        assert_eq!(changed.len(), MAX_EDITS);
        assert_eq!(stats.resolved, MAX_EDITS);
        assert_eq!(stats.checks, 1);
        assert!(repair(&layer, &markers, |_| Err("DRC unavailable")).is_err());
        assert_eq!(lines[&1], vec![(0., 1.), (10., 1.)]);
    }
}
