//! Explore displacement chains with one live transaction at a time.
//! The adapter uses the router's existing topology, search and copper checks.
use pyo3::prelude::*;
use std::collections::{BTreeMap, BTreeSet, VecDeque};

type Wire = i64;
type Gate = (usize, usize);
type Penalties = BTreeMap<usize, BTreeMap<usize, f64>>;
type Priority = (usize, usize, Wire);
const MAX_DEPTH: usize = 4;
const MAX_DISPLACED: usize = 12;
const MAX_TRIALS: usize = 64;

#[derive(Clone, PartialEq, Eq, PartialOrd, Ord)]
struct Trial {
    displaced: BTreeSet<Wire>,
    avoid: BTreeSet<Gate>,
    reverse: bool,
}

fn penalties(gates: &BTreeSet<Gate>, price: f64) -> Penalties {
    let mut result = Penalties::new();
    for &(layer, gate) in gates {
        result.entry(layer).or_default().insert(gate, price);
    }
    result
}

fn order(
    roots: &BTreeSet<Wire>,
    priorities: &BTreeMap<Wire, Priority>,
    reverse: bool,
) -> Vec<Wire> {
    let mut wires: Vec<_> = roots.iter().copied().collect();
    wires.sort_by_key(|wire| priorities[wire]);
    if reverse {
        wires.reverse();
    }
    wires
}

fn extend(
    trial: &Trial,
    owners: Vec<Wire>,
    protected: &BTreeSet<Wire>,
    target: Wire,
) -> Option<Trial> {
    let mut next = trial.clone();
    next.reverse = false;
    for owner in owners {
        if owner != target && !protected.contains(&owner) {
            next.displaced.insert(owner);
        }
    }
    (next.displaced.len() > trial.displaced.len() && next.displaced.len() <= MAX_DISPLACED)
        .then_some(next)
}

#[pyfunction(signature=(adapter,access,pending,protected,price,diagnose=false))]
pub fn recover_cascade(
    adapter: &Bound<'_, PyAny>,
    access: Vec<(Wire, usize, usize)>,
    pending: BTreeSet<Wire>,
    protected: BTreeSet<Wire>,
    price: f64,
    diagnose: bool,
) -> PyResult<(usize, usize, usize)> {
    let priorities: BTreeMap<_, _> = access
        .into_iter()
        .map(|(wire, a, b)| (wire, (a.min(b), a + b, wire)))
        .collect();
    let mut attempts = 0;
    let mut accepted = 0;
    let mut deepest = 0;
    let mut targets = order(&pending, &priorities, false);
    if diagnose {
        let mut rows = Vec::new();
        for &id in targets.iter().filter(|id| !protected.contains(id)).take(24) {
            if adapter.call_method0("expired")?.is_truthy()? {
                return Ok((0, 0, 0));
            }
            let (owners, gates): (Vec<Wire>, BTreeSet<Gate>) = adapter
                .call_method1("blockers", (id, Penalties::new()))?
                .extract()?;
            rows.push((id, owners, gates));
        }
        let sorted = crate::convergence::triage(rows, &protected);
        let rest = targets
            .into_iter()
            .filter(|w| !sorted.contains(w))
            .collect::<Vec<_>>();
        targets = sorted;
        targets.extend(rest);
    }
    for target in targets {
        if protected.contains(&target) {
            continue;
        }
        if attempts >= MAX_TRIALS || adapter.call_method0("expired")?.is_truthy()? {
            break;
        }
        let mut queue = VecDeque::from([(
            0,
            Trial {
                displaced: BTreeSet::new(),
                avoid: BTreeSet::new(),
                reverse: false,
            },
        )]);
        let first_attempt = attempts;
        let mut visited = BTreeSet::new();
        while let Some((depth, trial)) = queue.pop_front() {
            if diagnose && attempts - first_attempt >= 6 {
                break;
            }
            if !visited.insert(trial.clone()) {
                continue;
            }
            if attempts >= MAX_TRIALS || adapter.call_method0("expired")?.is_truthy()? {
                break;
            }
            attempts += 1;
            deepest = deepest.max(depth);
            adapter.call_method1(
                "begin",
                (trial.displaced.iter().copied().collect::<Vec<_>>(),),
            )?;
            let mut complete = true;
            for wire in
                std::iter::once(target).chain(order(&trial.displaced, &priorities, trial.reverse))
            {
                if adapter.call_method0("expired")?.is_truthy()? {
                    return Ok((attempts, accepted, deepest));
                }
                let penalty = if wire == target {
                    penalties(&trial.avoid, price)
                } else {
                    Penalties::new()
                };
                if adapter
                    .call_method1("place", (wire, &penalty))?
                    .is_truthy()?
                {
                    continue;
                }
                if diagnose
                    && wire == target
                    && !adapter.call_method0("expired")?.is_truthy()?
                    && adapter
                        .call_method1("alternate", (wire, &penalty))?
                        .is_truthy()?
                {
                    continue;
                }
                complete = false;
                if !trial.reverse && trial.displaced.len() > 1 {
                    queue.push_front((
                        depth,
                        Trial {
                            reverse: true,
                            ..trial.clone()
                        },
                    ));
                }
                if depth < MAX_DEPTH {
                    let (owners, gates): (Vec<Wire>, BTreeSet<Gate>) = adapter
                        .call_method1("blockers", (wire, penalty))?
                        .extract()?;
                    if let Some(next) = extend(&trial, owners, &protected, target) {
                        queue.push_back((depth + 1, next));
                    }
                    // Probe another corridor on the original topology. Never reuse
                    // transient gate indices created while displacing connections.
                    if depth == 0 && trial.avoid.is_empty() && !gates.is_empty() {
                        queue.push_front((
                            0,
                            Trial {
                                avoid: gates,
                                ..trial.clone()
                            },
                        ));
                    }
                }
                break;
            }
            if complete && adapter.call_method1("validate", (target,))?.is_truthy()? {
                adapter.call_method0("accept")?;
                accepted += 1;
                break;
            }
            adapter.call_method0("rollback")?;
        }
    }
    Ok((attempts, accepted, deepest))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn cycles_and_protected_roots_do_not_extend_chain() {
        let trial = Trial {
            displaced: BTreeSet::from([2]),
            avoid: BTreeSet::new(),
            reverse: false,
        };
        let protected = BTreeSet::from([3]);
        assert!(extend(&trial, vec![1, 2, 3], &protected, 1).is_none());
        assert_eq!(
            extend(&trial, vec![4, 4, 2], &protected, 1)
                .unwrap()
                .displaced,
            BTreeSet::from([2, 4])
        );
        assert!(extend(&trial, (5..19).collect(), &protected, 1).is_none());
    }
    #[test]
    fn narrowest_exit_first() {
        let priorities = BTreeMap::from([(1, (2, 4, 1)), (2, (1, 5, 2))]);
        assert_eq!(
            order(&BTreeSet::from([1, 2]), &priorities, false),
            vec![2, 1]
        );
    }
}
