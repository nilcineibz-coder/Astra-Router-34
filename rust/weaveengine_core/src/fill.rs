//! Bounded strict-fill slices on one portfolio worker while its peers negotiate.
use pyo3::prelude::*;
use std::collections::{BTreeSet, HashMap};

#[path = "copper33.rs"]
mod copper33;

type XY = (f64, f64);
type Window = (i64, i64, i64, (f64, f64, f64, f64));
type Contact = (XY, bool, u8, usize, i64);

#[pyclass]
#[derive(Default)]
pub struct FillSchedule {
    best: Option<usize>,
    last_round: usize,
    checkpoint: String,
    next: usize,
    exhausted: bool,
    preparing: bool,
    bridge_plateau: Option<(usize, usize, Option<usize>)>,
    bridge_source: String,
    pub(crate) sweep: crate::reconnect::Sweep,
}

#[pymethods]
impl FillSchedule {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    fn start(
        &mut self,
        valid: usize,
        checkpoint: &str,
        round: usize,
        wait: usize,
        variant: i64,
        workers: Vec<i64>,
    ) -> Option<usize> {
        if self.best != Some(valid) || round < self.last_round {
            self.best = Some(valid);
            self.last_round = round;
        }
        if self.checkpoint != checkpoint {
            self.checkpoint = checkpoint.to_owned();
            self.next = 0;
            self.exhausted = false;
            self.preparing = false;
        }
        let interval = if self.preparing { 1 } else { wait.max(1) };
        if self.exhausted
            || workers.len() < 2
            || workers.iter().max() != Some(&variant)
            || round.saturating_sub(self.last_round) < interval
        {
            return None;
        }
        self.last_round = round;
        self.preparing = false;
        Some(self.next)
    }

    fn advance(&mut self, next: usize, exhausted: bool) {
        self.next = next;
        self.exhausted = exhausted;
    }

    fn resume_preparation(&mut self) {
        self.preparing = true;
    }

    /// Revisit the most recent verified forest before the more expensive replay.
    /// Keep the worker election, source invalidation and round-robin sweep.
    fn dynamic_due33(
        &mut self,
        valid: usize,
        round: usize,
        wait: usize,
        variant: i64,
        workers: Vec<i64>,
        source: &str,
    ) -> Option<usize> {
        self.bridge_due(
            valid,
            round,
            wait.div_ceil(3).clamp(1, 3),
            variant,
            workers,
            source,
        )
    }

    #[staticmethod]
    fn contacts33(
        groups: (i64, i64),
        original: (i64, i64),
        contacts: Vec<copper33::Contact>,
        pitch: f64,
        span: f64,
        vias: bool,
        check: &Bound<'_, PyAny>,
    ) -> PyResult<Vec<copper33::Bridge>> {
        copper33::rank(groups, original, contacts, pitch, span, vias, || {
            check.call0().map(|_| ())
        })
    }

    // Allow newly eligible contacts on a replacement with an equal score.
    // Previously tried identities remain excluded within the same plateau.
    fn bridge_due(
        &mut self,
        valid: usize,
        round: usize,
        wait: usize,
        variant: i64,
        workers: Vec<i64>,
        source: &str,
    ) -> Option<usize> {
        if source != self.bridge_source {
            self.bridge_source = source.to_owned();
            if let Some((_, _, cursor)) = &mut self.bridge_plateau {
                cursor.get_or_insert(0);
            }
        }
        self.bridge_offset(valid, round, wait, variant, workers)
    }

    // Sweep in bounded batches without restarting at the busiest group
    // whenever an equally connected, shorter checkpoint replaces the old one.
    fn bridge_offset(
        &mut self,
        valid: usize,
        round: usize,
        wait: usize,
        variant: i64,
        workers: Vec<i64>,
    ) -> Option<usize> {
        let entry = self.bridge_plateau.get_or_insert((valid, round, Some(0)));
        if valid != entry.0 || round < entry.1 {
            if valid > entry.0 {
                self.sweep.improved();
            } else {
                self.sweep = Default::default();
            }
            *entry = (valid, round, Some(0));
        }
        if round - entry.1 < wait.max(1) || workers.iter().max() != Some(&variant) {
            return None;
        }
        entry.1 = round;
        entry.2
    }

    fn advance_bridges(&mut self, attempted: usize, remaining: usize) {
        self.sweep.advance(attempted);
        if let Some((_, _, cursor)) = &mut self.bridge_plateau {
            *cursor = cursor.and_then(|n| (attempted < remaining).then_some(n + attempted));
        }
    }

    /// One worker visits one page per round or per explicit transition.
    /// Round numbers can reset when a new negotiation cycle starts. Only a
    /// physical gain (or newly eligible tasks) warrants retrying old contacts.
    fn bridge_due38(
        &mut self,
        valid: usize,
        round: usize,
        variant: i64,
        workers: Vec<i64>,
        source: &str,
        transition: bool,
    ) -> Option<usize> {
        if workers.iter().max() != Some(&variant) {
            return None;
        }
        let entry = self.bridge_plateau.get_or_insert((valid, round, Some(0)));
        if valid != entry.0 {
            if valid > entry.0 {
                self.sweep.improved();
            } else {
                self.sweep = Default::default();
            }
            entry.0 = valid;
            entry.2 = Some(0);
        }
        if self.bridge_source != source {
            self.bridge_source = source.to_owned();
            entry.2.get_or_insert(0);
        }
        self.sweep.limit38.get_or_insert(4);
        if !transition && round == entry.1 {
            return None;
        }
        entry.1 = round;
        entry.2
    }

    fn advance_bridges38(&mut self, indices: Vec<usize>, remaining: usize) -> bool {
        let attempted = self.sweep.visited38(&indices);
        if let Some((_, _, cursor)) = &mut self.bridge_plateau {
            *cursor = cursor.and_then(|n| (attempted < remaining).then_some(n + attempted));
            return cursor.is_some();
        }
        false
    }

    /// A submission is not a gain. The caller supplies the controller's
    /// electrical verdict, or zero if no candidate was produced.
    fn outcome38(&mut self, gain: usize) -> usize {
        let limit = self.sweep.limit38.get_or_insert(4);
        *limit = if gain > 0 {
            (*limit * 2).min(16)
        } else {
            (*limit / 2).max(4)
        };
        *limit
    }

    fn batch_size38(&self) -> usize {
        self.sweep.limit38.unwrap_or(4)
    }

    /// Route from a smaller disconnected component towards a larger one.
    /// Prefer components offering many possible landings and shared by
    /// several pending roots. The normal global commit ordering is unchanged.
    #[staticmethod]
    fn signal_windows(
        roots: Vec<(i64, i64, i64, i64)>,
        groups: Vec<(i64, Vec<Vec<i64>>)>,
        pads: HashMap<i64, XY>,
        padding: f64,
        span: f64,
        offset: usize,
    ) -> (usize, Vec<Window>) {
        let mut by_pad = HashMap::new();
        for (net, parts) in groups {
            for part in parts {
                if let Some(&id) = part.iter().min() {
                    let size = part.len();
                    for p in part {
                        by_pad.insert((net, p), (size, id));
                    }
                }
            }
        }
        let mut demand = HashMap::<_, usize>::new();
        let mut candidates = Vec::new();
        for (w, net, a, b) in roots {
            let (Some(&left), Some(&right)) = (by_pad.get(&(net, a)), by_pad.get(&(net, b))) else {
                continue;
            };
            if left == right || left.0.max(right.0) < 2 {
                continue;
            }
            let (src, dst, group) = if left.0 <= right.0 {
                (a, b, right)
            } else {
                (b, a, left)
            };
            let (Some(&(x, y)), Some(&(u, v))) = (pads.get(&src), pads.get(&dst)) else {
                continue;
            };
            let width = (x - u).abs().max((y - v).abs());
            if !width.is_finite() || width + 2. * padding > span {
                continue;
            }
            // Reserve space to reach adjacent traces, within the ordinary
            // local window's bounds on both axes.
            let margin = (span / 6.).max(padding).min((span - width) / 2.);
            let rect = (
                x.min(u) - margin,
                y.min(v) - margin,
                x.max(u) + margin,
                y.max(v) + margin,
            );
            *demand.entry((net, group.1)).or_default() += 1;
            candidates.push((
                (net, group.1),
                group.0,
                (x - u).hypot(y - v),
                (w, src, dst, rect),
            ));
        }
        candidates.sort_by(|a, b| {
            demand[&b.0]
                .cmp(&demand[&a.0])
                .then(b.1.cmp(&a.1))
                .then(a.2.total_cmp(&b.2))
                .then(a.3 .0.cmp(&b.3 .0))
        });
        (
            candidates.len().saturating_sub(offset),
            candidates
                .into_iter()
                .skip(offset)
                .take(4)
                .map(|c| c.3)
                .collect(),
        )
    }

    /// Contact coordinates refer to measured copper only. Prefer nearby
    /// contacts, then an accessible layer and a real pad over a virtual pin.
    #[staticmethod]
    fn signal_contacts(origin: XY, contacts: Vec<Contact>, limit: usize) -> Vec<usize> {
        let distance = |(x, y): XY| (x - origin.0).hypot(y - origin.1);
        let mut order: Vec<_> = (0..contacts.len())
            .filter(|&i| distance(contacts[i].0).is_finite())
            .collect();
        order.sort_by(|&i, &j| {
            let (a, s, k, l, p) = contacts[i];
            let (b, t, m, r, q) = contacts[j];
            distance(a)
                .total_cmp(&distance(b))
                .then(t.cmp(&s))
                .then((k, l, p).cmp(&(m, r, q)))
        });
        let mut seen = BTreeSet::new();
        let mut terminals = BTreeSet::new();
        order
            .into_iter()
            .filter(|&i| {
                let ((x, y), _, _, layer, pad) = contacts[i];
                !terminals.contains(&pad)
                    && seen.insert((layer, (x * 1e8).round() as i64, (y * 1e8).round() as i64))
                    && terminals.insert(pad)
            })
            .take(limit)
            .collect()
    }

    /// The physical audit can remove a leg or a shared generated via. Map
    /// that deletion back to whole connections before trying strict routing.
    #[staticmethod]
    fn repaired_roots(
        connections: Vec<(i64, Option<i64>, Vec<i64>)>,
        removed: Vec<(String, i64)>,
    ) -> Option<Vec<i64>> {
        let mut roots = HashMap::new();
        let mut via_owners: HashMap<_, Vec<_>> = HashMap::new();
        for (wire, parent, sites) in connections {
            roots.insert(wire, parent.unwrap_or(wire));
            if parent.is_none() {
                for site in sites {
                    via_owners.entry(site).or_default().push(wire);
                }
            }
        }
        let mut result = BTreeSet::new();
        for (kind, id) in removed {
            match kind.as_str() {
                "trace" => {
                    result.insert(*roots.get(&id)?);
                }
                "via" => {
                    result.extend(via_owners.get(&id)?);
                }
                _ => return None, // Fixed fanout belongs to the prepared board.
            }
        }
        Some(result.into_iter().collect())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn supervised_pages_follow_validated_gains_and_ignore_cycle_resets() {
        let mut p = FillSchedule::new();
        assert_eq!(p.bridge_due38(50, 101, 0, vec![0, 1], "a", true), None);
        assert_eq!(p.bridge_due38(50, 101, 1, vec![0, 1], "a", false), None);
        assert_eq!(p.bridge_due38(50, 101, 1, vec![0, 1], "a", true), Some(0));
        assert_eq!(p.batch_size38(), 4);
        assert_eq!(p.outcome38(1), 8);
        assert_eq!(p.outcome38(2), 16);
        assert_eq!(p.outcome38(1), 16);
        assert_eq!(p.outcome38(0), 8);
        assert_eq!(p.outcome38(0), 4);
        assert_eq!(p.outcome38(0), 4);
        assert!(!p.advance_bridges38(vec![], 0));
        assert_eq!(p.bridge_due38(50, 1, 1, vec![1], "a", true), None);
        assert_eq!(p.bridge_due38(51, 1, 1, vec![1], "b", true), Some(0));
    }

    #[test]
    fn bridges_are_bounded_and_prefer_shared_actual_targets() {
        let mut p = FillSchedule::new();
        assert_eq!(p.bridge_offset(6, 1, 3, 0, vec![0]), None);
        assert_eq!(p.bridge_offset(6, 4, 3, 0, vec![0, 1]), None);
        assert_eq!(p.bridge_offset(6, 4, 3, 0, vec![0]), Some(0));
        p.advance_bridges(2, 5);
        assert_eq!(p.bridge_offset(6, 6, 3, 0, vec![0]), None);
        assert_eq!(p.bridge_offset(6, 7, 3, 0, vec![0]), Some(2));
        p.advance_bridges(3, 3);
        assert_eq!(p.bridge_offset(6, 10, 3, 0, vec![0]), None);
        assert_eq!(p.bridge_offset(7, 10, 3, 0, vec![0]), None);
        assert_eq!(p.bridge_offset(7, 13, 3, 0, vec![0]), Some(0));
        let (remaining, windows) = FillSchedule::signal_windows(
            vec![
                (1, 8, 2, 1),
                (2, 8, 1, 3),
                (3, 8, 5, 4),
                (4, 8, 1, 7),
                (5, 8, 6, 2),
                (6, 4, 1, 3),
            ],
            vec![(
                8,
                vec![vec![1, 2], vec![3], vec![4, 8], vec![5], vec![6], vec![7]],
            )],
            (1..=8)
                .map(|n| (n, (if n == 7 { 100. } else { n as f64 }, 0.)))
                .collect(),
            1.,
            12.,
            0,
        );
        assert_eq!(remaining, 3);
        assert_eq!(
            windows.iter().map(|r| (r.0, r.1, r.2)).collect::<Vec<_>>(),
            vec![(2, 3, 1), (5, 6, 2), (3, 5, 4)]
        );
        let contacts = vec![
            ((2., 0.), false, 2, 0, 9),
            ((2., 0.), true, 1, 3, 8),
            ((2., 0.), true, 0, 3, 1),
            ((1., 1.), false, 2, 1, 2),
            ((2., 0.), false, 1, 5, 1),
        ];
        assert_eq!(
            FillSchedule::signal_contacts((0., 0.), contacts, 4),
            vec![3, 2, 0]
        );
    }

    #[test]
    fn parked_replay_resumes_next_round_then_restores_normal_cadence() {
        let mut p = FillSchedule::new();
        let run = |p: &mut FillSchedule, r| p.start(80, "basis", r, 10, 1, vec![0, 1]);
        assert_eq!(run(&mut p, 5), None);
        assert_eq!(run(&mut p, 15), Some(0));
        p.advance(0, false);
        p.resume_preparation();
        assert_eq!(run(&mut p, 15), None);
        assert_eq!(run(&mut p, 16), Some(0));
        p.advance(4, false);
        assert_eq!(run(&mut p, 17), None);
        assert_eq!(run(&mut p, 26), Some(4));
    }

    #[test]
    fn one_worker_per_plateau_resumes_at_next_root() {
        let mut policy = FillSchedule::new();
        let run =
            |p: &mut FillSchedule, v, r, key, score, workers| p.start(score, key, r, 5, v, workers);
        assert_eq!(run(&mut policy, 1, 2, "a", 90, vec![0, 1]), None);
        assert_eq!(run(&mut policy, 0, 7, "a", 90, vec![0, 1]), None);
        assert_eq!(run(&mut policy, 1, 7, "a", 90, vec![0, 1]), Some(0));
        policy.advance(3, false);
        assert_eq!(run(&mut policy, 1, 12, "a", 90, vec![1]), None);
        assert_eq!(run(&mut policy, 1, 12, "a", 90, vec![0, 1]), Some(3));
        policy.advance(7, true);
        assert_eq!(run(&mut policy, 1, 18, "a", 90, vec![0, 1]), None);
        assert_eq!(run(&mut policy, 1, 20, "b", 92, vec![0, 1]), None);
        assert_eq!(run(&mut policy, 1, 25, "b", 92, vec![0, 1]), Some(0));
    }

    #[test]
    fn repair_maps_a_deleted_leg_and_a_shared_via_to_all_their_owners() {
        let wires = vec![
            (1, None, vec![10]),
            (2, None, vec![10]),
            (3, Some(2), vec![]),
        ];
        assert_eq!(
            FillSchedule::repaired_roots(
                wires.clone(),
                vec![("trace".into(), 3), ("via".into(), 10)]
            ),
            Some(vec![1, 2])
        );
        assert_eq!(
            FillSchedule::repaired_roots(wires, vec![("stub".into(), 3)]),
            None
        );
    }
}
