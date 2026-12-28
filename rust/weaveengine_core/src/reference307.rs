//! Stable terminal references for the manual editor. References describe intent,
//! never electrical continuity. Only the independently measured groups do that.
use pyo3::prelude::*;
use std::collections::{BTreeMap, BTreeSet};

type Id = i64;
type Wire = (Id, Id, Id); // net, endpoints
type Pair = (Id, Id, f64);
type Reference = (Id, Id, f64, String);
type Parts = Vec<Vec<Id>>;

#[derive(Default)]
struct Forest(BTreeMap<Id, Id>);

impl Forest {
    fn root(&mut self, mut id: Id) -> Id {
        while let Some(&parent) = self.0.get(&id) {
            if let Some(&grand) = self.0.get(&parent) {
                self.0.insert(id, grand);
            }
            id = parent;
        }
        id
    }
    fn connect(&mut self, a: Id, b: Id) -> bool {
        let (x, y) = (self.root(a), self.root(b));
        if x == y {
            return false;
        }
        self.0.insert(x.max(y), x.min(y));
        true
    }
}

// Some reduced snapshots retain only fragments. A branch at a via is
// ambiguous: do not claim to know which opposite pad was the destination.
fn through_vias(
    terminals: &BTreeMap<Id, (Id, usize)>,
    vias: &[(Id, Id)],
    wires: &[Wire],
) -> Vec<Wire> {
    let via: BTreeMap<_, _> = vias.iter().copied().collect();
    let net_of = |id: &Id| {
        terminals
            .get(id)
            .map(|t| t.0)
            .or_else(|| via.get(id).copied())
    };
    let mut adj: BTreeMap<Id, BTreeSet<Id>> = BTreeMap::new();
    for &(n, a, b) in wires {
        if a != b && net_of(&a) == Some(n) && net_of(&b) == Some(n) {
            adj.entry(a).or_default().insert(b);
            adj.entry(b).or_default().insert(a);
        }
    }
    let mut out = Vec::new();
    for (&a, &(net, _)) in terminals {
        for &first in adj.get(&a).into_iter().flatten() {
            if terminals.contains_key(&first) {
                continue;
            }
            let (mut prev, mut id) = (a, first);
            // A chain can contain each via at most once.
            for _ in 0..via.len() {
                let next = &adj[&id];
                if next.len() != 2 {
                    break;
                }
                let Some(&other) = next.iter().find(|&&v| v != prev) else {
                    break;
                };
                if terminals.contains_key(&other) {
                    if a < other {
                        out.push((net, a, other));
                    }
                    break;
                }
                (prev, id) = (id, other);
            }
        }
    }
    out
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn manual_references(
    groups: BTreeMap<Id, Parts>,
    centres: BTreeMap<Id, (f64, f64)>,
    vias: Vec<(Id, Id)>,
    roots: Vec<(Id, Id)>,
    connections: Vec<Wire>,
    manual: bool,
    wires: Vec<Wire>,
    backup: Vec<Wire>,
) -> BTreeMap<Id, Vec<Reference>> {
    let mut terminals = BTreeMap::new();
    let mut refs: BTreeMap<Id, Vec<Reference>> = BTreeMap::new();
    for (&n, parts) in &groups {
        for (i, part) in parts.iter().enumerate() {
            for &p in part {
                if centres.contains_key(&p) {
                    terminals.insert(p, (n, i));
                }
            }
        }
    }
    let mut edges = Vec::new();
    for (a, b) in roots {
        if let Some(&(net, _)) = terminals.get(&a) {
            edges.push(((net, a, b), "original"));
        }
    }
    let label = if manual { "legacy_pending" } else { "original" };
    edges.extend(connections.into_iter().map(|w| (w, label)));
    edges.extend(wires.iter().copied().map(|w| (w, "wire")));
    edges.extend(
        through_vias(&terminals, &vias, &wires)
            .into_iter()
            .map(|w| (w, "via_chain")),
    );
    edges.extend(backup.into_iter().map(|w| (w, "reconstructed")));

    // Prefer references inside the initial copper groups. After a cut these
    // reconnect the affected terminals before other, already open airwires.
    let mut forest = Forest::default();
    for within in [true, false] {
        for &((net, a, b), tag) in &edges {
            let (Some(&(na, i)), Some(&(nb, j))) = (terminals.get(&a), terminals.get(&b)) else {
                continue;
            };
            if net != na || net != nb || (i == j) != within || !forest.connect(a, b) {
                continue;
            }
            let ((x, y), (u, v)) = (centres[&a], centres[&b]);
            refs.entry(net)
                .or_default()
                .push((a, b, (x - u).hypot(y - v), tag.to_owned()));
        }
    }
    refs
}

#[pyfunction]
pub fn manual_pending(parts: Parts, refs: Vec<Reference>, fallback: Vec<Pair>) -> Vec<Pair> {
    let mut forest = Forest::default();
    let mut pads = BTreeSet::new();
    for group in parts {
        for &id in &group {
            pads.insert(id);
            forest.connect(group[0], id);
        }
    }
    // Contract actual copper first. Saved pairs cannot create phantom opens,
    // even if another trace, via or plane already connects the two groups.
    refs.into_iter()
        .map(|(a, b, d, _)| (a, b, d))
        .chain(fallback)
        .filter(|&(a, b, _)| pads.contains(&a) && pads.contains(&b) && forest.connect(a, b))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn original_beats_shorter_and_disappears_on_alternate_path() {
        let refs = manual_references(
            BTreeMap::from([(3, vec![vec![0, 1, 2]])]),
            BTreeMap::from([(0, (0., 0.)), (1, (9., 0.)), (2, (1., 0.))]),
            vec![],
            vec![(0, 1), (1, 2)],
            vec![],
            false,
            vec![],
            vec![(3, 0, 2)],
        );
        let open = manual_pending(
            vec![vec![0], vec![1, 2]],
            refs[&3].clone(),
            vec![(0, 2, 1.)],
        );
        assert_eq!(open, vec![(0, 1, 9.)]);
        assert!(manual_pending(vec![vec![0, 1, 2]], refs[&3].clone(), vec![]).is_empty());
    }

    #[test]
    fn via_fragments_need_unambiguous_terminal_pair() {
        let pads = BTreeMap::from([(0, (1, 0)), (1, (1, 0)), (2, (1, 0))]);
        let vias = [(10, 1), (11, 1)];
        let mut wires = vec![(1, 0, 10), (1, 10, 11), (1, 11, 1)];
        assert_eq!(through_vias(&pads, &vias, &wires), vec![(1, 0, 1)]);
        wires.push((1, 11, 2));
        assert!(through_vias(&pads, &vias, &wires).is_empty());
    }
}
