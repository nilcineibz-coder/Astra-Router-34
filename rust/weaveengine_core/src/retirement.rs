use pyo3::prelude::*;
use std::collections::{BTreeMap, BTreeSet};

type Parent = i64;
// Electrical loss and straight-line distance, keyed by original connection.
type Costs = BTreeMap<Parent, (f64, f64)>;
type Mandatory = BTreeSet<Parent>;

fn best(scores: BTreeMap<Parent, f64>, costs: &Costs, mandatory: &Mandatory) -> Option<Parent> {
    scores
        .into_iter()
        .max_by(|&(left, a), &(right, b)| {
            let (cost_a, length_a) = costs.get(&left).copied().unwrap_or((1., 0.));
            let (cost_b, length_b) = costs.get(&right).copied().unwrap_or((1., 0.));
            mandatory
                .contains(&right)
                .cmp(&mandatory.contains(&left))
                .then_with(|| (a / cost_a).total_cmp(&(b / cost_b)))
                .then_with(|| cost_b.total_cmp(&cost_a))
                .then_with(|| length_b.total_cmp(&length_a))
                .then_with(|| right.cmp(&left))
        })
        .map(|(parent, _)| parent)
}

#[pyfunction]
pub fn choose_retirements(
    mut conflicts: Vec<BTreeSet<Parent>>,
    costs: Costs,
    mandatory: Mandatory,
) -> Vec<Parent> {
    let mut retired = Vec::new();
    loop {
        let mut scores = BTreeMap::new();
        for conflict in &conflicts {
            for &parent in conflict {
                *scores.entry(parent).or_default() += 1.;
            }
        }
        let Some(parent) = best(scores, &costs, &mandatory) else {
            break;
        };
        conflicts.retain(|row| !row.contains(&parent));
        retired.push(parent);
    }
    retired
}

// A bridge may end mid-trace. Prefer unrelated nets if the supporting
// connection cannot be identified from the terminal alone.
#[pyfunction]
pub fn protected_parents(
    mut locked: Mandatory,
    bridge_nets: BTreeSet<i64>,
    roots: Vec<(Parent, i64)>,
) -> Mandatory {
    locked.extend(
        roots
            .into_iter()
            .filter_map(|(root, net)| bridge_nets.contains(&net).then_some(root)),
    );
    locked
}

// Each gate supplies capacity, load and the remaining load for each parent
// from TopoState.tally. Re-query after one eviction: a shared run can split
// or merge, and removing a via can change the topology itself.
#[pyfunction]
pub fn choose_overflow_evictions(
    gates: Vec<(f64, f64, BTreeMap<Parent, f64>)>,
    costs: Costs,
    mandatory: Mandatory,
) -> Option<Parent> {
    let mut scores = BTreeMap::new();
    for (capacity, load, remaining) in gates {
        // Match the state prefilter even at floating-point boundaries.
        if remaining.is_empty() || load <= capacity + 1e-9 {
            continue;
        }
        let excess = load - capacity;
        for (parent, after) in remaining {
            let delta = load - after;
            *scores.entry(parent).or_default() += if delta + 1e-9 >= excess {
                1.
            } else {
                delta.max(0.) / excess
            };
        }
    }
    best(scores, &costs, &mandatory)
}

// A root represents ALL the pieces between its original terminals.  The
// score estimates how hard the lost connection would be to restore. It is
// deliberately not used as a count of electrically connected pads.
type Terminals = (i64, i64, i64);
type Root33 = (Parent, Terminals, f64, f64, u32, usize, usize);
type Conflict33 = (String, i64, BTreeSet<Parent>);
type Signature = (Terminals, String, i64, Option<Terminals>);
type History = BTreeMap<Signature, (u64, u16)>;
type Trials = BTreeMap<Parent, (f64, f64, u16)>;
const MAX_MEMORY: usize = 2048;

#[pyfunction]
pub fn risk33(
    roots: Vec<Root33>,
    conflicts: Vec<Conflict33>,
    width: f64,
    currents: BTreeMap<i64, f64>,
    planes: BTreeSet<i64>,
    mut history: History,
    generation: u64,
) -> (Costs, History, BTreeMap<Parent, u16>) {
    let mut degree = BTreeMap::new();
    let mut pairs = BTreeMap::new();
    for &(wire, (net, a, b), ..) in &roots {
        *degree.entry((net, a)).or_insert(0usize) += 1;
        *degree.entry((net, b)).or_insert(0usize) += 1;
        pairs.insert(wire, (net, a.min(b), a.max(b)));
    }
    let mut repeated = BTreeMap::<Parent, u16>::new();
    history.retain(|_, (last, _)| generation.saturating_sub(*last) <= 8);
    for (kind, layer, row) in conflicts {
        for &wire in &row {
            let Some(&ends) = pairs.get(&wire) else {
                continue;
            };
            let peer = row
                .iter()
                .find(|&&id| id != wire)
                .and_then(|p| pairs.get(p))
                .copied();
            let key = (ends, kind.clone(), layer, peer);
            if history.len() >= MAX_MEMORY && !history.contains_key(&key) {
                continue;
            }
            let (last, hits) = history.entry(key).or_insert((generation, 1));
            // Many contacts / repair passes within a single checkpoint
            // constitute only one observation, even for a chain of vias.
            if *last != generation {
                *hits = hits.saturating_add(1);
                *last = generation;
            }
            let count = repeated.entry(wire).or_default();
            *count = (*count).max(*hits);
        }
    }
    let mut costs = Costs::new();
    for (wire, (net, a, b), length, drawn, fails, layers, vias) in roots {
        let leaves = u8::from(degree[&(net, a)] == 1) + u8::from(degree[&(net, b)] == 1);
        let width_risk = (drawn / width.max(1e-6) - 1.).clamp(0., 3.);
        let amp_risk = currents
            .get(&net)
            .copied()
            .unwrap_or_default()
            .clamp(0., 4.);
        let repeat = repeated.get(&wire).copied().unwrap_or(1).saturating_sub(1);
        let risk = 1.
            + 0.5 * width_risk
            + 0.5 * amp_risk
            + if planes.contains(&net) { 1. } else { 0. }
            + 0.25 * f64::from(leaves)
            + 0.25 / layers.max(1) as f64
            + 0.125 * (vias.min(4) as f64 + fails.min(4) as f64 + repeat.min(4) as f64);
        costs.insert(wire, (risk, length));
    }
    (costs, history, repeated)
}

// This is an optional second submission. Always submit the clean unpatched
// result first. Retry a recurrent identical obstruction at decreasing cadence.
#[pyfunction]
pub fn rescue_queue33(
    trials: Trials,
    seconds_left: f64,
    used: f64,
    commit: f64,
    available: u64,
) -> (Vec<Parent>, f64) {
    if seconds_left < 2.
        || used >= 0.84
        || commit >= 0.90
        || (available > 0 && available < (512 << 20))
    {
        return (Vec::new(), 0.);
    }
    let mut ranked: Vec<_> = trials
        .into_iter()
        .filter(|(_, (_, _, hits))| *hits <= 2 || hits.is_power_of_two() || hits % 16 == 0)
        .collect();
    ranked.sort_by(|(w, (r, len, count)), (v, (s, dist, other))| {
        count
            .cmp(other)
            .then_with(|| s.total_cmp(r))
            .then_with(|| len.total_cmp(dist))
            .then_with(|| w.cmp(v))
    });
    let selected = ranked.into_iter().take(4).map(|(wire, _)| wire).collect();
    (selected, (seconds_left - 1.).min(6.))
}

type Partitions = BTreeMap<i64, Vec<Vec<i64>>>;

fn membership(groups: Partitions) -> Option<BTreeMap<(i64, i64), usize>> {
    let mut owner = BTreeMap::new();
    for (net, parts) in groups {
        for (index, part) in parts.into_iter().enumerate() {
            for pad in part {
                owner.insert((net, pad), index).is_none().then_some(())?;
            }
        }
    }
    Some(owner)
}

// Called in the controller AFTER full validation. The same physical pads
// must remain present, each old component must survive intact and at least
// one of the retired pairs must actually have become connected.
#[pyfunction]
pub fn rescue_accept33(
    before: Partitions,
    after: Partitions,
    targets: Vec<Terminals>,
    claims: Vec<Terminals>,
) -> bool {
    let (Some(old), Some(new)) = (membership(before), membership(after)) else {
        return false;
    };
    if old.len() != new.len() || claims.is_empty() {
        return false;
    }
    let mut mapped = BTreeMap::new();
    for (&(net, pad), &part) in &old {
        let Some(&next) = new.get(&(net, pad)) else {
            return false;
        };
        if *mapped.entry((net, part)).or_insert(next) != next {
            return false;
        }
    }
    let joined =
        |(net, a, b)| new.contains_key(&(net, a)) && new.get(&(net, a)) == new.get(&(net, b));
    claims.into_iter().all(joined)
        && targets
            .into_iter()
            .any(|(n, a, b)| old.get(&(n, a)) != old.get(&(n, b)) && joined((n, a, b)))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn retirement33_weights_each_root_and_counts_once_per_checkpoint() {
        let roots = vec![
            (1, (10, 1, 2), 1., 0.6, 3, 1, 1),
            (2, (20, 3, 4), 1., 0.2, 0, 2, 0),
        ];
        let conflicts = vec![("clearance".to_string(), 0, Mandatory::from([1, 2])); 3];
        let score = |memory, generation| {
            risk33(
                roots.clone(),
                conflicts.clone(),
                0.2,
                BTreeMap::from([(10, 2.)]),
                BTreeSet::from([10]),
                memory,
                generation,
            )
        };
        let (costs, memory, hits) = score(History::new(), 1);
        assert_eq!(hits[&1], 1);
        assert!(costs[&1].0 > costs[&2].0);
        assert_eq!(
            choose_retirements(vec![Mandatory::from([1, 2])], costs, Mandatory::new()),
            vec![2]
        );
        let (_, memory, hits) = score(memory, 1);
        assert_eq!(hits[&1], 1);
        let (_, memory, hits) = score(memory, 2);
        assert_eq!(hits[&1], 2);
        assert_eq!(score(memory, 20).2[&1], 1);
    }
    #[test]
    fn rescue33_never_exchanges_contacts_or_accepts_a_false_claim() {
        let before = BTreeMap::from([(0, vec![vec![1], vec![2, 3], vec![4, 5]])]);
        let check = |parts, witness| {
            rescue_accept33(
                before.clone(),
                BTreeMap::from([(0, parts)]),
                vec![(0, 1, 3)],
                vec![witness],
            )
        };
        assert!(check(vec![vec![1, 2, 3], vec![4, 5]], (0, 1, 2)));
        assert!(!check(vec![vec![1, 2, 3], vec![4, 5]], (0, 1, 4)));
        assert!(!check(vec![vec![1, 2, 3, 4], vec![5]], (0, 1, 2)));
        assert!(!check(vec![vec![1, 2, 3, 4]], (0, 1, 2)));
        assert!(!check(vec![vec![1, 4, 5], vec![2, 3]], (0, 1, 4)));
    }
    #[test]
    fn reserved_gate_does_not_compete_with_occupied_gate() {
        let empty = (-0.25, 0., BTreeMap::new());
        let full = (1., 2., BTreeMap::from([(7, 1.)]));
        assert_eq!(
            choose_overflow_evictions(vec![empty.clone(), full], Costs::new(), Mandatory::new()),
            Some(7)
        );
        assert_eq!(
            choose_overflow_evictions(vec![empty], Costs::new(), Mandatory::new()),
            None
        );
    }
    #[test]
    fn greedy_and_protected() {
        let rows = vec![BTreeSet::from([1, 2]), BTreeSet::from([1, 3])];
        assert_eq!(
            choose_retirements(rows.clone(), Costs::new(), Mandatory::new()),
            vec![1]
        );
        assert_eq!(
            choose_retirements(rows.clone(), Costs::new(), Mandatory::from([1])),
            vec![2, 3]
        );
        assert_eq!(
            choose_retirements(rows, Costs::from([(1, (3., 0.))]), Mandatory::new()),
            vec![2, 3]
        );
    }
    #[test]
    fn keeps_longer_connection() {
        for row in [[1, 2], [2, 1]] {
            assert_eq!(
                choose_retirements(
                    vec![row.into()],
                    Costs::from([(1, (1., 8.)), (2, (1., 2.))]),
                    Mandatory::new()
                ),
                vec![2]
            );
        }
    }
    #[test]
    fn one_eviction_instead_of_two() {
        let remaining = BTreeMap::from([(1, 2.), (2, 3.), (3, 3.)]);
        let gates = vec![(2., 4., remaining.clone()); 2];
        let selected =
            choose_overflow_evictions(gates.clone(), Costs::new(), Mandatory::new()).unwrap();
        assert!(gates
            .iter()
            .all(|(capacity, _, row)| row[&selected] <= *capacity));
        assert!(remaining[&3] > 2.);
    }
}
