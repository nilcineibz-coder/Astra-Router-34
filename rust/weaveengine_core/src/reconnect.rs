//! Reconcile the search forest with electrically verified components.
//! A physical edge may have no corresponding ID in the search topology.
use pyo3::prelude::*;
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

type Id = i64;
type Pad = (Id, (f64, f64), Vec<usize>); // net, centre, routable layers
type Pads = HashMap<Id, Pad>;
type Pair = (Id, Id);
type Root = (Id, Id, Id, Id); // wire, net, original terminals
type Task = (Option<Id>, Id, Pair, Pair, &'static str);
type Counts = BTreeMap<&'static str, usize>;

// A search root is local to a topology and can disappear or be renumbered.
// Identify the actual attempt by its net, both physical pairs and search kind.
type Key = (Id, Pair, Pair, &'static str);

fn identity(job: &Task) -> Key {
    let pair = |(a, b): Pair| (a.min(b), a.max(b));
    (job.1, pair(job.2), pair(job.3), job.4)
}

#[derive(Default)]
pub(crate) struct Sweep {
    last: HashMap<Key, u64>,
    clock: u64,
    previous: u64,
    batch: Vec<Key>,
    // None keeps the original four-job pages for unsupervised searches.
    pub(crate) limit38: Option<usize>,
}

impl Sweep {
    pub(crate) fn improved(&mut self) {
        self.previous = self.clock;
        self.batch.clear();
    }

    pub(crate) fn advance(&mut self, attempted: usize) {
        for key in self.batch.drain(..).take(attempted) {
            self.clock += 1;
            self.last.insert(key, self.clock);
        }
    }

    /// Donor guides can reorder a page. A local interruption must leave
    /// every unvisited identity in the queue, even before the last attempt.
    pub(crate) fn visited38(&mut self, indices: &[usize]) -> usize {
        let mut visited = BTreeSet::new();
        for &i in indices {
            if let Some(&key) = self.batch.get(i) {
                if visited.insert(key) {
                    self.clock += 1;
                    self.last.insert(key, self.clock);
                }
            }
        }
        self.batch.clear();
        visited.len()
    }

    fn page(&mut self, counts: &mut Counts, mut jobs: Vec<Task>) -> Vec<Task> {
        // Drop closed contacts as the graph shrinks. Never retain maps, pad
        // geometry or an ever-growing log. The stable sort keeps the interleaved
        // order for new jobs, then retries the least recently attempted first.
        let mut prior = std::mem::take(&mut self.last);
        let mut fresh = 0;
        jobs.retain(|job| {
            let key = identity(job);
            if let Some(stamp) = prior.remove(&key) {
                self.last.insert(key, stamp);
                stamp <= self.previous
            } else {
                fresh += 1;
                true
            }
        });
        jobs.sort_by_key(|job| self.last.get(&identity(job)).copied().unwrap_or(0));
        counts.insert("remaining", jobs.len());
        counts.insert("untried", fresh);
        counts.insert("deferred_retries", jobs.len() - fresh);
        counts.insert(
            "nonisolated_due",
            jobs.iter().filter(|job| job.4 != "isolated").count(),
        );
        jobs.truncate(self.limit38.unwrap_or(4));
        self.batch = jobs.iter().map(identity).collect();
        jobs
    }
}

struct Forest(Vec<usize>);
impl Forest {
    fn find(&mut self, mut i: usize) -> usize {
        while self.0[i] != i {
            self.0[i] = self.0[self.0[i]];
            i = self.0[i];
        }
        i
    }
    fn link(&mut self, i: usize, j: usize) -> bool {
        let (a, b) = (self.find(i), self.find(j));
        self.0[a.max(b)] = a.min(b);
        a != b
    }
}

#[derive(Clone, Copy)]
struct Edge {
    source: Id,
    target: Id,
    cost: f64,
}
impl Edge {
    fn cmp(&self, other: &Self) -> std::cmp::Ordering {
        self.cost
            .total_cmp(&other.cost)
            .then(self.source.cmp(&other.source))
            .then(self.target.cmp(&other.target))
    }
}

/// Use the extra approach distance for a layer change to order attempts.
/// The actual local search still applies all project costs and constraints.
fn nearest(
    a: &[Id],
    b: &[Id],
    pads: &Pads,
    pitch: f64,
    tick: &mut impl FnMut() -> PyResult<()>,
) -> PyResult<Edge> {
    let mut best = Edge {
        source: a[0],
        target: b[0],
        cost: f64::INFINITY,
    };
    for &src in a {
        let (_, (x, y), layers) = &pads[&src];
        for &dst in b {
            tick()?;
            let (_, (u, v), other) = &pads[&dst];
            let dist = (x - u).hypot(y - v);
            if dist > best.cost {
                continue;
            }
            let cost = dist
                + if layers.iter().any(|l| other.contains(l)) {
                    0.
                } else {
                    pitch
                };
            let e = Edge {
                source: src,
                target: dst,
                cost,
            };
            if e.cmp(&best).is_lt() {
                best = e;
            }
        }
    }
    Ok(best)
}

#[derive(Clone)]
struct Job {
    wire: Option<Id>,
    net: Id,
    witness: Pair,
    approach: Edge,
    size: usize,
    target: Id,
    lane: usize,
}

/// Keep real pending edges where possible. Contract them just for planning:
/// Prim then needs only one nearest incoming edge per remaining component.
/// No matrix of all possible pad pairs survives the scan.
fn ordered(
    roots: Vec<Root>,
    groups: Vec<(Id, Vec<Vec<Id>>)>,
    pads: &Pads,
    planes: HashSet<Id>,
    pitch: f64,
    tick: &mut impl FnMut() -> PyResult<()>,
) -> PyResult<(Counts, Vec<Task>)> {
    let mut roots_by_net = BTreeMap::<Id, Vec<_>>::new();
    for (w, n, a, b) in roots {
        roots_by_net.entry(n).or_default().push((w, a, b));
    }
    let mut counts = Counts::new();
    let mut jobs = vec![];
    let mut demand = HashMap::<(Id, Id), usize>::new();
    let mut seen = BTreeSet::new();
    for (net, mut parts) in groups {
        if parts.len() < 2 {
            continue;
        }
        let plane = planes.contains(&net);
        if !seen.insert(net) {
            return Err(crate::invalid("duplicated electrical partition"));
        }
        let mut owner = HashMap::new();
        let mut invalid = false;
        for (i, part) in parts.iter_mut().enumerate() {
            part.sort_unstable();
            invalid |= part.is_empty();
            for &p in part.iter() {
                if owner.insert(p, i).is_some()
                    || !matches!(pads.get(&p),Some((n,(x,y),_)) if *n==net && x.is_finite() && y.is_finite())
                {
                    invalid = true;
                }
            }
        }
        if invalid {
            *counts.entry("invalid_partition").or_default() += 1;
            continue;
        }
        let mut forest = Forest((0..parts.len()).collect());
        let mut original = roots_by_net.remove(&net).unwrap_or_default();
        original.sort_unstable();
        for (w, a, b) in original {
            let (Some(&i), Some(&j)) = (owner.get(&a), owner.get(&b)) else {
                continue;
            };
            if !forest.link(i, j) {
                continue;
            }
            let (mut left, mut right) = (&parts[owner[&a]], &parts[owner[&b]]);
            let mut witness = (a, b);
            if left.len() > right.len() {
                std::mem::swap(&mut left, &mut right);
                witness = (b, a);
            }
            let approach = nearest(left, right, pads, pitch, tick)?;
            let lane = if plane {
                2
            } else if right.len() > 1 {
                1
            } else {
                3
            };
            *demand.entry((net, right[0])).or_default() += 1;
            jobs.push(Job {
                wire: Some(w),
                net,
                witness,
                approach,
                size: right.len(),
                target: right[0],
                lane,
            });
        }
        let mut clusters = BTreeMap::<usize, Vec<Id>>::new();
        for (i, part) in parts.iter().enumerate() {
            clusters.entry(forest.find(i)).or_default().extend(part);
        }
        if clusters.len() < 2 {
            continue;
        }
        let mut clusters: Vec<_> = clusters.into_values().collect();
        for c in &mut clusters {
            c.sort_unstable();
        }
        clusters.sort_by_key(|c| c[0]);
        let mut used = vec![false; clusters.len()];
        let mut nearest_in = vec![None::<Edge>; clusters.len()];
        let mut i = 0;
        for _ in 1..clusters.len() {
            used[i] = true;
            for (j, next) in clusters.iter().enumerate() {
                if used[j] {
                    continue;
                }
                let e = nearest(&clusters[i], next, pads, pitch, tick)?;
                if nearest_in[j].is_none_or(|last| e.cmp(&last).is_lt()) {
                    nearest_in[j] = Some(e);
                }
            }
            let Some((j, mut edge)) = nearest_in
                .iter()
                .enumerate()
                .filter_map(|(j, op)| op.map(|e| (j, e)))
                .filter(|(j, _)| !used[*j])
                .min_by(|a, b| a.1.cmp(&b.1))
            else {
                break;
            };
            i = j;
            if parts[owner[&edge.source]].len() > parts[owner[&edge.target]].len() {
                std::mem::swap(&mut edge.source, &mut edge.target);
            }
            let larger = &parts[owner[&edge.target]];
            *demand.entry((net, larger[0])).or_default() += 1;
            jobs.push(Job {
                wire: None,
                net,
                witness: (edge.source, edge.target),
                approach: edge,
                target: larger[0],
                size: larger.len(),
                lane: if plane { 2 } else { 0 },
            });
        }
    }
    // Give signals without a root, alternate contacts, plane accesses and
    // isolated pairs all a turn. Never change global Comp-Star ordering.
    const LABELS: [&str; 4] = ["missing_root", "contact", "plane", "isolated"];
    let mut lanes: [Vec<Job>; 4] = Default::default();
    for job in jobs {
        lanes[job.lane].push(job);
    }
    for (i, lane) in lanes.iter_mut().enumerate() {
        counts.insert(LABELS[i], lane.len());
        lane.sort_by(|a, b| {
            let shared = |j: &Job| demand[&(j.net, j.target)];
            // For missing links and planes try short access first.
            let priority = if i == 1 {
                shared(b).cmp(&shared(a)).then(b.size.cmp(&a.size))
            } else {
                std::cmp::Ordering::Equal
            };
            priority
                .then(a.approach.cmp(&b.approach))
                .then(a.net.cmp(&b.net))
                .then(a.wire.cmp(&b.wire))
        });
    }
    let rows = lanes.iter().map(Vec::len).max().unwrap_or(0);
    let tasks = (0..rows)
        .flat_map(|i| lanes.iter().filter_map(move |v| v.get(i)))
        .map(|j| {
            (
                j.wire,
                j.net,
                j.witness,
                (j.approach.source, j.approach.target),
                LABELS[j.lane],
            )
        })
        .collect();
    Ok((counts, tasks))
}

fn plan(
    roots: Vec<Root>,
    groups: Vec<(Id, Vec<Vec<Id>>)>,
    pads: &Pads,
    planes: HashSet<Id>,
    pitch: f64,
    offset: usize,
    tick: &mut impl FnMut() -> PyResult<()>,
) -> PyResult<(Counts, Vec<Task>)> {
    let (mut counts, jobs) = ordered(roots, groups, pads, planes, pitch, tick)?;
    counts.insert("remaining", jobs.len().saturating_sub(offset));
    Ok((counts, jobs.into_iter().skip(offset).take(4).collect()))
}

#[pyfunction]
#[pyo3(signature = (roots, groups, pads, planes, pitch, offset, check, schedule=None))]
pub fn reconnect_plan(
    roots: Vec<Root>,
    groups: Vec<(Id, Vec<Vec<Id>>)>,
    pads: Pads,
    planes: HashSet<Id>,
    pitch: f64,
    offset: usize,
    check: &Bound<'_, PyAny>,
    schedule: Option<PyRefMut<'_, crate::fill::FillSchedule>>,
) -> PyResult<(Counts, Vec<Task>)> {
    let mut counter = 0u32;
    let mut tick = || {
        counter = counter.wrapping_add(1);
        if counter % 4096 == 0 {
            check.call0()?;
        }
        Ok(())
    };
    if let Some(mut schedule) = schedule {
        let (mut counts, jobs) = ordered(roots, groups, &pads, planes, pitch, &mut tick)?;
        let batch = schedule.sweep.page(&mut counts, jobs);
        Ok((counts, batch))
    } else {
        plan(roots, groups, &pads, planes, pitch, offset, &mut tick)
    }
}

#[cfg(test)]
#[path = "reconnect_tests.rs"]
mod tests;
