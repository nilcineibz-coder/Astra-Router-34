//! Bounded one- and two-branch repairs between verified physical components.
use pyo3::prelude::*;
use std::collections::{BTreeMap, BTreeSet};

// Group ID (a real terminal), number of real terminals, contact with an island.
type Group = (i64, usize, bool);
// Group IDs, physical approach length, straight approach obstructed.
type Link = (i64, i64, f64, bool);

#[derive(Clone)]
struct Trial {
    gain: usize,
    obstructions: usize,
    length: f64,
    edges: Vec<usize>,
}

#[pyfunction]
fn regional_plane_bridges(
    groups: Vec<Group>,
    focus: Vec<i64>,
    links: Vec<Link>,
    limit: usize,
) -> Vec<Vec<usize>> {
    let groups: BTreeMap<_, _> = groups
        .into_iter()
        .map(|(id, pads, live)| (id, (pads, live)))
        .collect();
    let focus: BTreeSet<_> = focus.into_iter().collect();
    let mut adjacent = BTreeMap::<i64, Vec<(usize, i64)>>::new();
    for (idx, &(a, b, length, _)) in links.iter().enumerate() {
        if a == b
            || !length.is_finite()
            || length < 0.0
            || !groups.contains_key(&a)
            || !groups.contains_key(&b)
        {
            continue;
        }
        adjacent.entry(a).or_default().push((idx, b));
        adjacent.entry(b).or_default().push((idx, a));
    }
    let mut trials = Vec::new();
    let order = |a: &Trial, b: &Trial| {
        a.obstructions
            .cmp(&b.obstructions)
            .then(b.gain.cmp(&a.gain))
            .then(a.length.total_cmp(&b.length))
            .then(a.edges.cmp(&b.edges))
    };
    let mut offer = |trial: Trial| {
        trials.push(trial);
        if trials.len() >= limit.saturating_mul(2).max(16) {
            trials.sort_by(order);
            trials.truncate(limit);
        }
    };
    for (&middle, links_at_group) in &adjacent {
        if groups[&middle].1 {
            continue;
        }
        for &(trunk, live) in links_at_group {
            if !groups[&live].1 {
                continue;
            }
            let (_, _, distance, blocked) = links[trunk];
            if focus.contains(&middle) || focus.contains(&live) {
                offer(Trial {
                    gain: groups[&middle].0,
                    obstructions: blocked as usize,
                    length: distance,
                    edges: vec![trunk],
                });
            }
            for &(branch, peer) in links_at_group {
                if groups[&peer].1 || !(focus.contains(&peer) || focus.contains(&middle)) {
                    continue;
                }
                let (_, _, length, blocked_branch) = links[branch];
                offer(Trial {
                    gain: groups[&middle].0 + groups[&peer].0,
                    obstructions: blocked as usize + blocked_branch as usize,
                    length: distance + length,
                    edges: vec![trunk, branch],
                });
            }
        }
    }
    // Two already-live groups can gain one connection without any orphan.
    for (idx, &(a, b, length, blocked)) in links.iter().enumerate() {
        if a != b
            && length.is_finite()
            && length >= 0.0
            && (focus.contains(&a) || focus.contains(&b))
            && groups.get(&a).is_some_and(|g| g.1)
            && groups.get(&b).is_some_and(|g| g.1)
        {
            offer(Trial {
                gain: 1,
                obstructions: blocked as usize,
                length,
                edges: vec![idx],
            });
        }
    }
    trials.sort_by(order);
    trials
        .into_iter()
        .take(limit)
        .map(|trial| trial.edges)
        .collect()
}

pub fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(regional_plane_bridges, module)?)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn both_orphans_use_one_live_trunk() {
        let groups = vec![(1, 1, false), (2, 1, false), (3, 2, true), (4, 1, true)];
        let edges = vec![(1, 2, 1., false), (2, 3, 2., false), (1, 4, 6., false)];
        let plans = regional_plane_bridges(groups.clone(), vec![1], edges, 10);
        assert_eq!(plans[0], vec![1, 0]);
        assert!(plans.contains(&vec![2]));
        assert!(regional_plane_bridges(
            groups,
            vec![1],
            vec![(1, 2, 1., false), (2, 9, 1., false)],
            10
        )
        .is_empty());
    }
}
