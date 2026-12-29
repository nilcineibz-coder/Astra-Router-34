//! Advisory observations only. A new gate with a recycled ID is never evidence.
//! Hold one compact conflict per root, not a copy of its route or the board.
use pyo3::prelude::*;
use std::collections::{BTreeMap, BTreeSet};

const LIMIT: usize = 2048;
const OWNERS: usize = 8;
type Point = (f64, f64);
type Edge = (Point, Point);
type Input = (usize, usize, Point, Edge, f64, Vec<usize>);
type Decision = (usize, u16, f64);
#[derive(Clone)]
struct Observation {
    layer: usize,
    near: Point,
    edge: Edge,
    capacity: f64,
    owners: Vec<usize>,
    last: u64,
    repetitions: u16,
}
impl Observation {
    fn similarity(&self, previous: &Self, pitch: f64) -> f64 {
        if self.layer != previous.layer
            || self.edge != previous.edge
            || (self.capacity - previous.capacity).abs() > 1e-7
        {
            return 0.;
        }
        let displacement = (self.near.0 - previous.near.0).hypot(self.near.1 - previous.near.1);
        let distance = (1. - displacement / pitch).max(0.);
        let overlap = self
            .owners
            .iter()
            .filter(|id| previous.owners.contains(id))
            .count();
        let union = previous.owners.len() + self.owners.len() - overlap;
        if union == 0 {
            distance
        } else {
            distance * overlap as f64 / union as f64
        }
    }
}

#[pyclass]
#[derive(Default)]
pub struct ConflictHistory39 {
    recent: BTreeMap<usize, Observation>,
}

#[pymethods]
impl ConflictHistory39 {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    /// Called once per attempt, only for wires actually observed in this round.
    /// Unchanged nearby blockers matter even when another region makes progress.
    fn observe(
        &mut self,
        turn: u64,
        pitch: f64,
        rows: Vec<Input>,
    ) -> (Vec<Decision>, Vec<Vec<usize>>, usize) {
        self.recent
            .retain(|_, old| turn >= old.last && turn - old.last <= 3);
        let pitch = pitch.max(1e-6);
        let mut decisions = Vec::new();
        let mut shared: BTreeMap<(usize, usize), BTreeSet<usize>> = BTreeMap::new();
        for (wire, layer, near, (a, b), capacity, mut owners) in rows.into_iter().take(LIMIT) {
            if !capacity.is_finite()
                || ![a.0, a.1, b.0, b.1, near.0, near.1]
                    .iter()
                    .all(|v| v.is_finite())
            {
                continue;
            }
            owners.retain(|owner| *owner != wire);
            owners.sort_unstable();
            owners.dedup();
            owners.truncate(OWNERS);
            let edge = if a < b { (a, b) } else { (b, a) };
            let mut now = Observation {
                layer,
                near,
                edge,
                capacity,
                owners,
                last: turn,
                repetitions: 1,
            };
            let mut similarity = 0.;
            if let Some(old) = self.recent.get(&wire) {
                if old.last == turn {
                    continue;
                }
                similarity = now.similarity(old, pitch);
                if similarity >= 0.5 {
                    now.repetitions = old.repetitions.saturating_add(1);
                }
            } else if self.recent.len() >= LIMIT {
                // Never grow past the per-worker allowance.
                continue;
            }
            let penalty = if now.repetitions > 1 {
                pitch * (now.repetitions as f64).ln_1p() * similarity
            } else {
                0.
            };
            decisions.push((wire, now.repetitions, penalty));
            if now.repetitions >= 3 {
                for &owner in &now.owners {
                    let group = shared.entry((layer, owner)).or_default();
                    group.insert(wire);
                    group.insert(owner);
                }
            }
            self.recent.insert(wire, now);
        }
        let mut groups: Vec<Vec<usize>> = shared
            .into_values()
            .map(|row| row.into_iter().collect())
            .collect();
        groups.sort_by(|a, b| b.len().cmp(&a.len()).then_with(|| a.cmp(b)));
        groups.dedup();
        groups.truncate(64);
        (decisions, groups, self.recent.len())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn row(id: usize, owner: usize) -> Input {
        (id, 1, (2., 1.), ((2., 0.), (2., 2.)), 1., vec![owner])
    }
    #[test]
    fn local_repeat_is_independent_of_other_regions_and_expires() {
        let mut m = ConflictHistory39::default();
        for i in 1..=3 {
            let (out, groups, _) =
                m.observe(i, 0.4, vec![row(3, 1), row(4, 1), row(50, 60 + i as usize)]);
            assert_eq!(out[0].1, i as u16);
            assert_eq!(out[2].1, 1);
            assert_eq!(out[0].2 > 0., i > 1);
            if i == 3 {
                assert_eq!(groups, vec![vec![1, 3, 4]]);
            }
        }
        assert!(m.observe(3, 0.4, vec![row(3, 1)]).0.is_empty());
        let mut moved = row(3, 1);
        moved.3 .0 = (1., 0.);
        assert_eq!(m.observe(4, 0.4, vec![moved]).0[0].1, 1);
        assert_eq!(m.observe(5, 0.4, vec![row(4, 2)]).0[0].1, 1);
        assert_eq!(m.observe(10, 0.4, vec![]).2, 0);
    }
    #[test]
    fn bounded_unknown_and_crowded_regions() {
        let mut m = ConflictHistory39::default();
        let rows = (0..LIMIT * 2).map(|i| row(i, 123)).collect();
        assert_eq!(m.observe(1, 0.3, rows).2, LIMIT);
        assert_eq!(m.observe(2, 0.3, vec![row(LIMIT + 1, 0)]).2, LIMIT);
    }
}
