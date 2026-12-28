//! Prefer coherent bundles before commit. Once a small group has been
//! rerouted, compare realized copper, never just the gate-midpoint proxy.
use crate::humanize::energy::geometry_advice;
use pyo3::prelude::*;
use std::collections::{BTreeMap, BTreeSet};
type Point = (f64, f64);
type Step = (Point, f64, f64, Vec<usize>);

// Rows include the occupancy and owners seen before this insertion.
// Neighbours that stay together across adjacent gates share a corridor.
fn estimate(steps: Vec<Step>, weight: f64, pitch: f64) -> f64 {
    let mut value = geometry_advice(vec![steps.iter().map(|s| s.0).collect()], vec![], vec![]);
    for pair in steps.windows(2) {
        let (a, _, _, left) = &pair[0];
        let (b, cap, load, right) = &pair[1];
        let length = (a.0 - b.0).hypot(a.1 - b.1);
        if *load <= 0. || *cap <= 0. {
            continue;
        }
        let shared = left.iter().any(|w| right.contains(w));
        let fraction = ((load + weight) / cap).min(1.);
        // Avoid fragmenting a bundle or consuming the last lane for a short crossing.
        let mismatch = if shared { 0. } else { 0.08 };
        value += length.min(4. * pitch) * (mismatch + 0.12 * fraction.powi(4));
    }
    value
}

#[pyfunction]
#[pyo3(signature = (chosen, rows, weight, pitch, corridor=None))]
pub fn incremental_choice(
    chosen: usize,
    rows: Vec<(f64, Vec<Step>)>,
    weight: f64,
    pitch: f64,
    corridor: Option<(Vec<(usize, Point, bool)>, Vec<(usize, Point)>)>,
) -> PyResult<usize> {
    let bonus = match (corridor, rows.get(chosen)) {
        (Some((path, signature)), Some((_, items))) => {
            crate::buses28::preference(path, signature, items.iter().map(|s| (s.1, s.2)), weight)
        }
        _ => 0.,
    };
    let scores: Vec<_> = rows
        .into_iter()
        .map(|(base, path)| (base, estimate(path, weight, pitch)))
        .collect();
    if chosen >= scores.len() {
        return Err(pyo3::exceptions::PyValueError::new_err("invalid candidate"));
    }
    let mut best = chosen;
    // Preserve the global selector's decision unless geometry itself improves.
    let mut improvement = bonus;
    for i in 0..scores.len() {
        let gain = scores[chosen].1 - scores[i].1 - (scores[i].0 - scores[chosen].0).max(0.);
        if gain > improvement + 1e-9 {
            best = i;
            improvement = gain;
        }
    }
    Ok(best)
}

#[pyfunction]
pub fn incremental_group(round: usize, gates: Vec<(usize, usize, f64, Vec<usize>)>) -> Vec<usize> {
    if round == 0 || round % 4 != 0 {
        return vec![];
    }
    let mut impact = BTreeMap::new();
    let mut ranked = vec![];
    for (layer, gate, excess, wires) in gates {
        let roots: BTreeSet<_> = wires.into_iter().collect();
        if excess <= 0. || roots.is_empty() {
            continue;
        }
        for w in &roots {
            *impact.entry(*w).or_insert(0.) += excess;
        }
        ranked.push((excess, layer, gate, roots));
    }
    if ranked.is_empty() {
        return vec![];
    }
    ranked.sort_by(|a, b| b.0.total_cmp(&a.0).then((a.1, a.2).cmp(&(b.1, b.2))));
    // Rotate across the worst passages, so a fixed blockage cannot monopolise trials.
    let at = (round / 4 - 1) % ranked.len().min(8);
    let mut owners: Vec<_> = ranked[at].3.iter().copied().collect();
    owners.sort_by(|a, b| impact[b].total_cmp(&impact[a]).then(a.cmp(b)));
    owners.truncate(2);
    owners
}

type Fault = (usize, String, Vec<i64>, f64);
#[pyclass]
pub struct Drawing {
    faults: BTreeMap<(usize, String, Vec<i64>), Vec<f64>>,
    excess: f64,
    energy: f64,
}
#[pymethods]
impl Drawing {
    #[new]
    fn new(
        excess: f64,
        paths: Vec<Vec<Point>>,
        vias: usize,
        pitch: f64,
        issues: Vec<Fault>,
    ) -> Self {
        let mut faults = BTreeMap::new();
        for (layer, kind, mut wires, depth) in issues {
            wires.sort();
            faults
                .entry((layer, kind, wires))
                .or_insert_with(Vec::new)
                .push(depth);
        }
        for depths in faults.values_mut() {
            depths.sort_by(|a, b| b.total_cmp(a));
        }
        let length: f64 = paths
            .iter()
            .flat_map(|p| p.windows(2))
            .map(|s| (s[0].0 - s[1].0).hypot(s[0].1 - s[1].1))
            .sum();
        let energy =
            length + 4. * geometry_advice(paths, vec![], vec![]) + 6. * pitch * (vias as f64);
        Self {
            faults,
            excess,
            energy,
        }
    }
    fn improves(&self, old: &Drawing) -> bool {
        if self.excess > old.excess + 1e-9 || !self.energy.is_finite() {
            return false;
        }
        for (key, depths) in &self.faults {
            let Some(prev) = old.faults.get(key) else {
                return false;
            };
            if depths.len() > prev.len() || depths.iter().zip(prev).any(|(a, b)| *a > *b + 1e-9) {
                return false;
            }
        }
        let count = |x: &Drawing| x.faults.values().map(Vec::len).sum::<usize>();
        count(self) < count(old)
            || self.excess < old.excess - 1e-9
            || self.energy < old.energy - 1e-6
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn order_and_rotation() {
        let g = vec![(1, 3, 2., vec![4, 4, 2, 1]), (0, 1, 1., vec![4, 8])];
        assert!(incremental_group(3, g.clone()).is_empty());
        assert_eq!(incremental_group(4, g.clone()), vec![4, 1]);
        assert_eq!(incremental_group(8, g), vec![4, 8]);
    }
    #[test]
    fn coherent_neighbours() {
        let path = |n| vec![((0., 0.), 4., 1., vec![1]), ((1., 0.), 4., 1., vec![n])];
        assert!(estimate(path(1), 1., 0.4) < estimate(path(2), 1., 0.4));
    }
    #[test]
    fn geometry_guard() {
        let make = |x, d| Drawing::new(x, vec![], 0, 0.4, vec![(0, "gap".into(), vec![1], d)]);
        assert!(make(1., 0.2).improves(&make(2., 0.2)));
        assert!(!make(1., 0.3).improves(&make(2., 0.2)));
        assert!(!make(2., 0.1).improves(&make(1., 0.2)));
    }
}
