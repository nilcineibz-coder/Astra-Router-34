//! Score counterfactual copper cuts on a single repaired net. All IDs are
//! local to this observation. No references survive the next topology edit.
use pyo3::{exceptions::PyValueError, prelude::*};
use std::collections::{BTreeMap, BTreeSet};

type Root = i64;
type Edge = (usize, usize);
type Risks = BTreeMap<Root, (f64, usize, usize)>;

struct Net {
    // Fixed copper has no owner. A via with multiple users stays conductive
    // until the last owner is withdrawn. A root can own several nodes.
    owners: Vec<Vec<Root>>,
    edges: Vec<Edge>,
    pads: Vec<usize>,
    witnesses: Vec<Edge>,
}

struct State {
    groups: usize,
    joined: Vec<bool>,
}

fn find(parents: &mut [usize], mut n: usize) -> usize {
    while parents[n] != n {
        parents[n] = parents[parents[n]];
        n = parents[n];
    }
    n
}

impl Net {
    fn state(&self, removed: &BTreeSet<Root>) -> State {
        let active: Vec<_> = self
            .owners
            .iter()
            .map(|ids| ids.is_empty() || ids.iter().any(|id| !removed.contains(id)))
            .collect();
        let mut parents: Vec<_> = (0..active.len()).collect();
        for &(a, b) in &self.edges {
            if active[a] && active[b] {
                let left = find(&mut parents, a);
                let right = find(&mut parents, b);
                parents[left] = right;
            }
        }
        let mut marked = vec![false; active.len()];
        let mut groups = 0;
        for &pad in &self.pads {
            let group = find(&mut parents, pad);
            if !marked[group] {
                marked[group] = true;
                groups += 1;
            }
        }
        let joined = self
            .witnesses
            .iter()
            .map(|&(a, b)| find(&mut parents, a) == find(&mut parents, b))
            .collect();
        State { groups, joined }
    }

    fn risk(&self, costs: BTreeMap<Root, f64>, collective: bool) -> Risks {
        let mut removed = BTreeSet::new();
        let mut before = self.state(&removed);
        let mut scores = Risks::new();
        for (root, cost) in costs {
            removed.insert(root);
            let after = self.state(&removed);
            let broken = before
                .joined
                .iter()
                .zip(&after.joined)
                .filter(|(old, new)| **old && !**new)
                .count();
            let split = after.groups.saturating_sub(before.groups);
            // Costs already include the normal loss of one independent wire.
            // Prefer keeping a witnessed trunk; never use this score to grant
            // clearance, connectivity or acceptance of a candidate.
            let risk = cost + 4. * broken as f64 + 2. * split.saturating_sub(1) as f64;
            scores.insert(root, (risk, broken, split));
            if collective && broken == 0 {
                // Account for parallel trunks: either one can be removed,
                // but preserve the last remaining route to a witnessed pad.
                before = after;
            } else {
                removed.remove(&root);
            }
        }
        scores
    }
}

#[pyfunction]
pub fn dependency_risk39(
    owners: Vec<Vec<Root>>,
    edges: Vec<Edge>,
    pads: Vec<usize>,
    witnesses: Vec<Edge>,
    costs: BTreeMap<Root, f64>,
    collective: bool,
) -> PyResult<Risks> {
    let n = owners.len();
    if n > 1024
        || edges.len() > 4096
        || costs.len() > 256
        || witnesses.len() > 1024
        || pads.len() > n
        || pads.iter().any(|&i| i >= n || !owners[i].is_empty())
        || edges
            .iter()
            .chain(&witnesses)
            .any(|&(a, b)| a >= n || b >= n)
        || costs.values().any(|cost| !cost.is_finite() || *cost <= 0.)
    {
        return Err(PyValueError::new_err(
            "invalid or oversized dependency graph",
        ));
    }
    Ok(Net {
        owners,
        edges,
        pads,
        witnesses,
    }
    .risk(costs, collective))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn dependent_via_and_its_pieces_are_removed_together() {
        let net = Net {
            owners: vec![vec![], vec![], vec![7], vec![7], vec![7], vec![]],
            edges: vec![(0, 2), (2, 3), (3, 4), (4, 1), (3, 5)],
            pads: vec![0, 1, 5],
            witnesses: vec![(1, 5), (0, 5)],
        };
        let scores = net.risk(BTreeMap::from([(7, 1.)]), false);
        assert_eq!(scores[&7], (11., 2, 2));
    }
    #[test]
    fn last_shared_branch_is_spared_without_freezing_the_net() {
        let net = Net {
            owners: vec![vec![], vec![], vec![1, 2], vec![1], vec![2], vec![]],
            edges: vec![(0, 2), (2, 3), (2, 4), (3, 1), (4, 1)],
            pads: vec![0, 1, 5],
            witnesses: vec![(0, 1), (1, 5)],
        };
        let costs = BTreeMap::from([(2, 1.), (1, 1.)]);
        let independent = net.risk(costs.clone(), false);
        assert_eq!(independent[&1], (1., 0, 0));
        assert_eq!(independent[&2], (1., 0, 0));
        let joint = net.risk(costs, true);
        assert_eq!(joint[&1], (1., 0, 0));
        assert_eq!(joint[&2], (5., 1, 1));
    }
}
