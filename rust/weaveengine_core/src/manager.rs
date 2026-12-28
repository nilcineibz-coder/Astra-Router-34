//! Decide when to revisit actual isolated terminals on validated copper.
//! No board-specific identifiers and no changes to physical design rules.
use pyo3::prelude::*;
use std::collections::{BTreeMap, BTreeSet};
type Groups = BTreeMap<i64, Vec<Vec<i64>>>;

#[pyclass]
#[derive(Default)]
pub struct RecoveryManager {
    source: String,
    best: usize,
    since: usize,
    previous: usize,
    cursor: usize,
    exhausted: bool,
    next: usize,
    reviewed: BTreeSet<i64>,
    last_review: Option<usize>,
    review: bool,
}
#[pymethods]
impl RecoveryManager {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    fn due(
        &mut self,
        valid: usize,
        source: String,
        round: usize,
        wait: usize,
        worker: i64,
        workers: Vec<i64>,
    ) -> bool {
        self.review = false;
        if round < self.previous || valid != self.best || self.source.is_empty() {
            self.since = round;
        }
        if self.source != source || round < self.previous || valid != self.best {
            self.source = source;
            self.cursor = 0;
            self.exhausted = false;
            self.next = self.since.saturating_add(wait.max(1));
        }
        self.previous = round;
        self.best = valid;
        if self.exhausted
            || round < self.next
            || workers.into_iter().min().unwrap_or(worker) != worker
        {
            return false;
        }
        self.next = round.saturating_add(2);
        true
    }

    // Recheck provisional signal reservations against actual routed copper.
    // One elected worker, one batch every two rounds, even during global progress.
    fn post_commit(&mut self, round: usize, worker: i64, workers: Vec<i64>) -> bool {
        self.review = round > 0
            && workers.into_iter().min().unwrap_or(worker) == worker
            && self
                .last_review
                .map_or(true, |last| round >= last.saturating_add(2));
        if self.review {
            self.last_review = Some(round);
        }
        self.review
    }

    // Classify using the present electrical partition, not the initial
    // rejection alone. Multi-pad islands need a bridge, not one via per pad.
    fn jobs(
        &mut self,
        groups: Groups,
        planes: BTreeSet<i64>,
        failures: Vec<(i64, String)>,
        limit: usize,
    ) -> (Vec<i64>, BTreeMap<String, usize>) {
        let review = std::mem::take(&mut self.review);
        let reasons: BTreeMap<_, _> = failures.into_iter().collect();
        let mut counts = BTreeMap::new();
        let mut jobs = Vec::new();
        for (net, parts) in groups {
            if parts.len() < 2 || net < 0 {
                continue;
            }
            let n = parts.len() - 1;
            if !planes.contains(&net) {
                *counts.entry("signal_bridge".into()).or_default() += n;
                continue;
            }
            let mut islands = 0usize;
            for part in parts {
                if part.len() != 1 {
                    islands += 1;
                    continue;
                }
                let id = part[0];
                if review && (!reasons.contains_key(&id) || self.reviewed.contains(&id)) {
                    continue;
                }
                let reason = match reasons.get(&id).map(String::as_str) {
                    Some("beyond_reach" | "no_plane_landing") => "plane_access",
                    Some("clearance_or_keepout") => "clearance_or_keepout",
                    _ => "isolated_pad",
                };
                *counts.entry(reason.into()).or_default() += 1;
                jobs.push((std::cmp::Reverse(n), reason == "plane_access", net, id));
            }
            if islands > 1 {
                *counts.entry("island_bridge".into()).or_default() += islands - 1;
            }
        }
        jobs.sort_unstable();
        let ids: Vec<_> = jobs
            .iter()
            .skip(if review { 0 } else { self.cursor })
            .take(limit)
            .map(|x| x.3)
            .collect();
        if review {
            counts.insert("post_commit".into(), ids.len());
            self.reviewed.extend(ids.iter().copied());
            if ids.len() < limit {
                self.last_review = Some(usize::MAX);
            }
            return (ids, counts);
        }
        self.cursor += ids.len();
        self.exhausted = self.cursor >= jobs.len();
        (ids, counts)
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn review_is_bounded_and_does_not_consume_regular_jobs() {
        let mut m = RecoveryManager::default();
        let groups = BTreeMap::from([(1, vec![vec![4, 5], vec![8], vec![9]])]);
        assert!(!m.post_commit(1, 1, vec![0, 1]));
        for (round, id) in [(1, 8), (3, 9)] {
            assert!(m.post_commit(round, 0, vec![0, 1]));
            assert_eq!(
                m.jobs(
                    groups.clone(),
                    BTreeSet::from([1]),
                    vec![(8, String::new()), (9, String::new())],
                    1
                )
                .0,
                vec![id]
            );
        }
        assert_eq!(m.jobs(groups, BTreeSet::from([1]), vec![], 2).0, vec![8, 9]);
    }
    #[test]
    fn progress_restarts_wait_and_single_owner() {
        let mut m = RecoveryManager::default();
        for (r, v, w, expected) in [
            (1, 10, 0, false),
            (6, 11, 0, false),
            (11, 11, 1, false),
            (11, 11, 0, true),
            (12, 11, 0, false),
        ] {
            assert_eq!(m.due(v, v.to_string(), r, 5, w, vec![1, 0]), expected);
        }
    }
    #[test]
    fn isolates_only_and_batches() {
        let mut m = RecoveryManager::default();
        let groups = Groups::from([
            (1, vec![vec![2, 3], vec![4], vec![5]]),
            (2, vec![vec![6], vec![7]]),
        ]);
        let mut get = || {
            m.jobs(
                groups.clone(),
                [1].into(),
                vec![(4, "beyond_reach".into())],
                1,
            )
        };
        let (ids, c) = get();
        assert_eq!(ids, [5]);
        assert_eq!(c["signal_bridge"], 1);
        assert_eq!(get().0, [4]);
        assert!(get().0.is_empty());
    }
}
