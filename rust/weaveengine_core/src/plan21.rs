//! Soft, deterministic reservations. Every original candidate remains eligible.
use pyo3::prelude::*;
use std::collections::{BTreeMap as Map, BTreeSet as Set, VecDeque};
type Paths = Vec<Vec<Vec<usize>>>;
type Prices = Vec<Vec<f64>>;
#[derive(Clone)]
struct Edge {
    to: usize,
    rev: usize,
    cap: usize,
    cost: i64,
}
fn edge(g: &mut [Vec<Edge>], a: usize, b: usize, cap: usize, cost: i64) {
    let (i, j) = (g[a].len(), g[b].len());
    g[a].push(Edge {
        to: b,
        rev: j,
        cap,
        cost,
    });
    g[b].push(Edge {
        to: a,
        rev: i,
        cap: 0,
        cost: -cost,
    });
}
// One assignment problem per end. Reverse arcs let a constrained escape
// displace an earlier flexible choice. Overflow arcs prevent infeasibility.
fn assign(slots: &[Vec<usize>], cost: &Prices, capacity: &Map<usize, usize>) -> Vec<usize> {
    let n = slots.len();
    let sink = n + 1 + capacity.len();
    let mut g = vec![vec![]; sink + 1];
    let mut ids = Map::new();
    for (i, (&k, &c)) in capacity.iter().enumerate() {
        let v = n + 1 + i;
        ids.insert(k, v);
        edge(&mut g, v, sink, c, 0);
        edge(&mut g, v, sink, n, 1000);
    }
    for (i, row) in slots.iter().enumerate() {
        edge(&mut g, 0, i + 1, 1, 0);
        for (j, k) in row.iter().enumerate() {
            edge(
                &mut g,
                i + 1,
                ids[k],
                1,
                (cost[i][j].clamp(0., 1e6) * 1000.).round() as i64,
            );
        }
    }
    for _ in 0..n {
        let mut d = vec![i64::MAX; g.len()];
        let mut prev = vec![(0, 0); g.len()];
        let mut q = VecDeque::from([0]);
        let mut queued = vec![false; g.len()];
        d[0] = 0;
        while let Some(u) = q.pop_front() {
            queued[u] = false;
            if u == sink {
                continue;
            }
            for (i, e) in g[u].iter().enumerate() {
                if e.cap > 0 && d[u] + e.cost < d[e.to] {
                    d[e.to] = d[u] + e.cost;
                    prev[e.to] = (u, i);
                    if !queued[e.to] {
                        q.push_back(e.to);
                        queued[e.to] = true
                    }
                }
            }
        }
        if d[sink] == i64::MAX {
            break;
        }
        let mut v = sink;
        while v != 0 {
            let (u, i) = prev[v];
            let j = g[u][i].rev;
            g[u][i].cap -= 1;
            g[v][j].cap += 1;
            v = u;
        }
    }
    (1..=n)
        .map(|i| g[i][1..].iter().position(|e| e.cap == 0).unwrap_or(0))
        .collect()
}

#[pyfunction]
pub fn reserve21(
    paths: Paths,
    mut costs: Prices,
    weights: Vec<f64>,
    mut space: Vec<f64>,
    held: Vec<f64>,
    strength: f64,
) -> PyResult<(Prices, usize, usize)> {
    let n = paths.len();
    for (a, b) in space.iter_mut().zip(held) {
        *a -= b;
    }
    if n != weights.len()
        || n != costs.len()
        || paths.iter().enumerate().any(|(i, r)| {
            r.is_empty()
                || r.len() != costs[i].len()
                || r.iter().flatten().any(|k| *k >= space.len())
        })
    {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "invalid corridor dimensions",
        ));
    }
    let mut demand = Map::<usize, f64>::new();
    let mut widest = Map::<usize, f64>::new();
    for (i, row) in paths.iter().enumerate() {
        let min = costs[i].iter().copied().fold(f64::INFINITY, f64::min);
        for c in &mut costs[i] {
            *c = (*c - min) / strength.max(1e-6)
        }
        for &k in row.iter().flatten().collect::<Set<_>>() {
            *demand.entry(k).or_default() += weights[i];
            let w = widest.entry(k).or_default();
            *w = w.max(weights[i]);
        }
    }
    let scarce = |k: &usize| demand[k] > space[*k].max(weights_floor(widest[k])) + 1e-8;
    let mut hints: Prices = paths.iter().map(|r| vec![0.; r.len()]).collect();
    let mut reservations = 0;
    for reverse in [false, true] {
        let mut caps = Map::new();
        let mut slots = vec![];
        for row in &paths {
            let mut ends = vec![];
            for p in row {
                let gate = if reverse {
                    p.iter().rev().take(5).copied().find(scarce)
                } else {
                    p.iter().take(5).copied().find(scarce)
                };
                let k = gate.unwrap_or(space.len());
                caps.entry(k).or_insert_with(|| {
                    gate.map_or(n, |a| {
                        (space[a] / weights_floor(widest[&a])).floor() as usize
                    })
                });
                ends.push(k);
            }
            slots.push(ends);
        }
        if caps.keys().all(|k| *k == space.len()) {
            continue;
        }
        let selected = assign(&slots, &costs, &caps);
        for (i, &chosen) in selected.iter().enumerate() {
            if slots[i].iter().any(|k| *k != slots[i][chosen]) {
                reservations += 1;
            }
            for (j, k) in slots[i].iter().enumerate() {
                if *k != slots[i][chosen] {
                    hints[i][j] += 0.24;
                }
            }
        }
    }
    // Projected dual prices on shared passages, using the actual track weights.
    let mut price = Map::<usize, f64>::new();
    for step in 1..=6 {
        let mut used = Map::<usize, f64>::new();
        for (i, row) in paths.iter().enumerate() {
            let score = |j: usize| {
                costs[i][j] + hints[i][j] + row[j].iter().filter_map(|k| price.get(k)).sum::<f64>()
            };
            let j = (0..row.len())
                .min_by(|&a, &b| score(a).total_cmp(&score(b)))
                .unwrap();
            for &k in &row[j] {
                if scarce(&k) {
                    *used.entry(k).or_default() += weights[i];
                }
            }
        }
        for &k in used.keys() {
            price.entry(k).or_default();
        }
        for (&k, p) in &mut price {
            let w = weights_floor(widest[&k]);
            *p = (*p
                + 0.12 * (used.get(&k).copied().unwrap_or(0.) - space[k].max(0.))
                    / w
                    / (step as f64).sqrt())
            .max(0.);
        }
    }
    for (i, row) in paths.iter().enumerate() {
        for (j, p) in row.iter().enumerate() {
            let pressure = p.iter().filter_map(|k| price.get(k)).sum::<f64>();
            hints[i][j] = strength * (hints[i][j] + pressure.ln_1p());
        }
    }
    Ok((hints, reservations, price.len()))
}
fn weights_floor(w: f64) -> f64 {
    w.max(1e-6)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn reroutes_flexible_exit() {
        assert_eq!(
            assign(
                &[vec![1, 2], vec![1]],
                &vec![vec![0., 0.3], vec![0.]],
                &Map::from([(1, 1), (2, 1)])
            ),
            vec![1, 0]
        );
    }
    #[test]
    fn guide_not_veto() {
        let (p, n, _) = reserve21(
            vec![vec![vec![0], vec![1]], vec![vec![0]]],
            vec![vec![1., 1.1], vec![1.]],
            vec![1., 1.],
            vec![1., 1.],
            vec![0., 0.],
            1.,
        )
        .unwrap();
        assert!(n > 0 && p[0][0] > p[0][1] && p[1][0].is_finite());
    }
    #[test]
    fn independent_layers() {
        let (p, n, _) = reserve21(
            vec![vec![vec![0]], vec![vec![1]]],
            vec![vec![0.], vec![0.]],
            vec![1., 1.],
            vec![1., 1.],
            vec![0., 0.],
            1.,
        )
        .unwrap();
        assert_eq!((p, n), (vec![vec![0.], vec![0.]], 0));
    }
}

// Sort by support first, squared movement second. Fixed anchors are handled
// separately by the caller. Only consider rows within local travel limits.
pub fn row_axis(sorted: &[f64]) -> f64 {
    let median = sorted[sorted.len() / 2];
    let mean = sorted.iter().sum::<f64>() / sorted.len() as f64;
    let score = |x: f64| {
        sorted
            .iter()
            .map(|v| (v - x).powi(2).min(0.01))
            .sum::<f64>()
    };
    [median, mean, (median + mean) / 2.]
        .into_iter()
        .min_by(|a, b| score(*a).total_cmp(&score(*b)))
        .unwrap()
}

type Job = (Option<i64>, i64, (i64, i64), (i64, i64), String);
#[pyfunction]
pub fn rescue21(
    job: Job,
    groups: Vec<(i64, Vec<Vec<i64>>)>,
    source: (f64, f64),
    dest: (f64, f64),
    span: f64,
) -> Option<Job> {
    let (id, net, witness, (a, b), lane) = job;
    if lane == "plane" || a == b {
        return None;
    }
    // Far endpoints and absent roots need a nearby trunk. Reverse the access
    // when a lone target can join the connected source component.
    let parts = &groups.iter().find(|(n, _)| *n == net)?.1;
    let source_group = parts.iter().find(|p| p.contains(&a))?;
    if source_group.contains(&b) || source_group.len() < 2 {
        return None;
    }
    let size = parts.iter().find(|p| p.contains(&b))?.len();
    if size >= source_group.len()
        && id.is_some()
        && (source.0 - dest.0).hypot(source.1 - dest.1) < span
    {
        return None;
    }
    Some((id, net, witness, (b, a), lane))
}
#[cfg(test)]
mod recovery_tests {
    use super::*;
    #[test]
    fn reversed_contact() {
        let j = (None, 3, (1, 2), (1, 2), "contact".to_string());
        let g = vec![(3, vec![vec![1, 4], vec![2]])];
        assert_eq!(
            rescue21(j.clone(), g, (0., 0.), (40., 0.), 10.).unwrap().3,
            (2, 1)
        );
        assert!(rescue21(
            j,
            vec![(4, vec![vec![1, 4], vec![2]])],
            (0., 0.),
            (40., 0.),
            10.
        )
        .is_none());
    }
    #[test]
    fn row_minimizes_motion() {
        assert!((row_axis(&[0., 0.01, 0.05]) - 0.02).abs() < 1e-7);
    }
}
