//! Decide what to do at a negotiation barrier. The caller owns the sole clock.
use pyo3::prelude::*;
use std::collections::VecDeque;
use std::hash::{Hash, Hasher};

// Keep only compact conflict fingerprints. A match requests review; it can
// never authorize a route or change the electrical score.
const RECENT: usize = 128;
type Gate = (usize, usize, Vec<usize>);

#[pyclass]
#[derive(Default)]
pub struct Management38 {
    validated: usize,
    idle: usize,
    best_deficit: Option<usize>,
    recent: VecDeque<u64>,
}

#[pymethods]
impl Management38 {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    // Returns (recombine, review, repeated frontier, rounds since real gain).
    // Do not use elapsed time, wire length or the absolute round counter here.
    #[allow(clippy::too_many_arguments)]
    fn observe(
        &mut self,
        validated: usize,
        deficit: usize,
        mut pending: Vec<usize>,
        mut gates: Vec<Gate>,
        recurring_drc: bool,
        review_after: usize,
    ) -> (bool, bool, bool, usize) {
        pending.sort_unstable();
        gates.sort_unstable();
        let mut state = std::collections::hash_map::DefaultHasher::new();
        pending.hash(&mut state);
        gates.hash(&mut state);
        let signature = state.finish();
        let better = self.best_deficit.is_none_or(|d| deficit < d);
        if self.best_deficit.is_none() || validated > self.validated {
            self.recent.clear();
            self.idle = 0;
            self.validated = validated;
            self.best_deficit = Some(deficit);
        } else {
            self.idle = self.idle.saturating_add(1);
            if better {
                self.best_deficit = Some(deficit);
                self.recent.clear();
            }
        }
        let repeated = self.recent.contains(&signature);
        if self.recent.len() >= RECENT {
            self.recent.pop_front();
        }
        self.recent.push_back(signature);
        let interval = review_after.max(1);
        let review = self.idle > 0 && self.idle % interval == 0;
        // Trigger earlier on a physical conflict or a recurring bottleneck.
        let replan = recurring_drc || repeated || review;
        (replan, review, repeated, self.idle)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn new_conflicts_can_continue_beyond_one_hundred_rounds() {
        let mut m = Management38::default();
        for id in 0..501 {
            let (_, review, repeated, idle) = m.observe(22, 1, vec![id], vec![], false, 5);
            assert_eq!(idle, id);
            assert_eq!(review, id > 0 && id % 5 == 0);
            assert!(!repeated);
        }
        assert_eq!(m.recent.len(), RECENT);
    }

    #[test]
    fn a_real_gain_reopens_work_and_an_order_change_is_a_new_conflict() {
        let mut m = Management38::default();
        let gates = vec![(1, 5, vec![3, 4])];
        m.observe(22, 2, vec![3, 2], gates.clone(), false, 5);
        assert_eq!(
            m.observe(22, 2, vec![2, 3], gates.clone(), false, 5),
            (true, false, true, 1)
        );
        assert_eq!(
            m.observe(23, 2, vec![2, 3], gates, false, 5),
            (false, false, false, 0)
        );
        let reversed = vec![(1, 5, vec![4, 3])];
        assert_eq!(
            m.observe(23, 2, vec![2, 3], reversed, true, 5),
            (true, false, false, 1)
        );
    }
}
