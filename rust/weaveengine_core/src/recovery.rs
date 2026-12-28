//! Local decisions. No component names, stack depth or board-specific constants.
use pyo3::prelude::*;
use std::collections::{BTreeMap, BTreeSet, HashMap};
type Pt = (f64, f64);
type Cell = (i32, i32);
type History = HashMap<Cell, (usize, usize, usize)>;

// Observations are transient indices into the caller's blocked sites.
#[pyfunction]
fn region_round(
    previous: History,
    sites: Vec<(Pt, usize)>,
    gains: Vec<Pt>,
    pitch: f64,
    maximum: usize,
) -> (History, Vec<(Cell, usize, Vec<usize>)>) {
    let cell = |(x, y): Pt| ((x / pitch).floor() as i32, (y / pitch).floor() as i32);
    let improved: BTreeSet<_> = gains.into_iter().map(cell).collect();
    let mut buckets = BTreeMap::<Cell, Vec<usize>>::new();
    for (i, &(p, _)) in sites.iter().enumerate() {
        buckets.entry(cell(p)).or_default().push(i);
    }
    let mut next = History::new();
    let mut due = Vec::new();
    for (k, ids) in buckets {
        let floor = ids.iter().map(|&i| sites[i].1).max().unwrap_or(0);
        let (mut level, mut age, low) = previous.get(&k).copied().unwrap_or((floor, 0, ids.len()));
        level = level.max(floor);
        let progress = improved.contains(&k) || ids.len() < low;
        age = if progress { 0 } else { age + 1 };
        next.insert(k, (level, age, if progress { ids.len() } else { low }));
        if age >= 5 && level < maximum {
            due.push((k, level + 1, ids));
        }
    }
    due.sort_by_key(|(_, _, ids)| std::cmp::Reverse(ids.len()));
    for (key, level, _) in &due {
        let state = next.get_mut(key).unwrap();
        state.0 = *level;
        state.1 = 0;
    }
    (next, due)
}

// Only narrow bridges between substantial lobes survive this test. Exact
// electrical connectivity is recomputed from the realized copper at acceptance.
#[pyfunction]
fn plane_bridges(
    py: Python<'_>,
    islands: Vec<(i64, usize, Py<PyAny>, usize)>,
    radius: f64,
) -> PyResult<Vec<(i64, usize, Py<PyAny>)>> {
    let mut out = vec![];
    for (net, layer, island, n) in islands {
        if n < 2 {
            continue;
        }
        let shape = island.bind(py);
        let inner = shape.call_method1("buffer", (-radius,))?;
        if !inner.hasattr("geoms")? || inner.getattr("geoms")?.len()? < 2 {
            continue;
        }
        let lobes = inner.call_method1("buffer", (radius * 1.02,))?;
        let thin = shape.call_method1("difference", (lobes,))?;
        let tree = py
            .import("shapely")?
            .getattr("STRtree")?
            .call1((inner.getattr("geoms")?,))?;
        for part in py
            .import("shapely")?
            .call_method1("get_parts", (thin,))?
            .try_iter()?
        {
            let part = part?;
            if part.getattr("area")?.extract::<f64>()? < radius * radius * 0.02 {
                continue;
            }
            if tree
                .call_method1("query", (&part, "dwithin", radius * 1.1))?
                .len()?
                >= 2
            {
                let zone = part.call_method1("buffer", (radius,))?;
                out.push((net, layer, zone.unbind()));
            }
        }
    }
    Ok(out)
}

#[pyfunction]
fn bridge_costs(net: i64, hits: Vec<(usize, i64)>, pitch: f64, via: bool) -> BTreeMap<usize, f64> {
    let mut charges = BTreeMap::new();
    for (i, owner) in hits {
        if owner != net {
            charges.insert(i, pitch * if via { 12. } else { 6. });
        }
    }
    charges
}

// Group by shared blocker. Each root counts once regardless of gate count.
#[pyfunction]
fn exchange_batches(rows: Vec<(usize, Vec<usize>)>) -> Vec<(Vec<usize>, Vec<usize>)> {
    let mut options = BTreeMap::<usize, Vec<usize>>::new();
    let mut groups = BTreeMap::<usize, Vec<usize>>::new();
    for (w, mut owners) in rows {
        owners.sort_unstable();
        owners.dedup();
        if owners.is_empty() || owners.len() > 3 || owners.contains(&w) || options.contains_key(&w)
        {
            continue;
        }
        for &b in &owners {
            groups.entry(b).or_default().push(w);
        }
        options.insert(w, owners);
    }
    let mut plans = vec![];
    for wires in groups.values() {
        let mut targets = vec![];
        let mut ripped = BTreeSet::new();
        for &w in wires {
            let mut all = ripped.clone();
            all.extend(options[&w].iter().copied());
            if all.len() <= 3 {
                ripped = all;
                targets.push(w);
            }
            if targets.len() == 5 {
                break;
            }
        }
        if !targets.is_empty() {
            plans.push((targets, ripped.into_iter().collect::<Vec<_>>()));
        }
    }
    plans.sort_by_key(|(ts, bs)| (std::cmp::Reverse(ts.len()), bs.len()));
    let mut seen = BTreeSet::new();
    plans.retain(|(ts, _)| seen.insert(ts.clone()));
    plans.truncate(3);
    plans
}

// Test only verified partitions. A split creates no credit even when the
// endpoints are represented by many routing segments.
#[pyfunction]
fn preserves_contacts(prior: Vec<Vec<i64>>, current: Vec<Vec<i64>>) -> bool {
    let mut owners = HashMap::new();
    for (idx, part) in current.into_iter().enumerate() {
        for pad in part {
            owners.insert(pad, idx);
        }
    }
    prior.iter().filter(|part| part.len() > 1).all(|part| {
        let first = owners.get(&part[0]);
        first.is_some() && part.iter().all(|p| owners.get(p) == first)
    })
}

#[pyfunction]
fn escape_paths(start: Pt, targets: Vec<Pt>, reach: f64, direct: bool) -> Vec<Vec<Pt>> {
    let mut paths = Vec::new();
    let (x, y) = start;
    for (u, v) in targets {
        let (dx, dy) = (u - x, v - y);
        let d = dx.abs().min(dy.abs());
        let (a, b) = (dx.signum() * d, dy.signum() * d);
        let r = dx.hypot(dy);
        if r < 1e-8 || r > reach {
            continue;
        }
        if direct {
            paths.push((r, vec![start, (u, v)]));
        }
        let mid = ((x + u) / 2., (y + v) / 2.);
        for m in [
            (x, v),
            (u, y),
            (x + a, y + b),
            (u - a, v - b),
            (mid.0 - dy / 2., mid.1 + dx / 2.),
            (mid.0 + dy / 2., mid.1 - dx / 2.),
        ] {
            let l = (m.0 - x).hypot(m.1 - y);
            let h = (m.0 - u).hypot(m.1 - v);
            if l.min(h) > 1e-7 && l + h <= reach + 1e-9 {
                paths.push((l + h, vec![start, m, (u, v)]));
            }
        }
    }
    paths.sort_by(|a, b| a.0.total_cmp(&b.0));
    paths.dedup();
    paths.into_iter().map(|(_, p)| p).take(192).collect()
}
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(region_round, m)?)?;
    m.add_function(wrap_pyfunction!(plane_bridges, m)?)?;
    m.add_function(wrap_pyfunction!(bridge_costs, m)?)?;
    m.add_function(wrap_pyfunction!(preserves_contacts, m)?)?;
    m.add_function(wrap_pyfunction!(exchange_batches, m)?)?;
    m.add_function(wrap_pyfunction!(escape_paths, m)?)
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn local_clock() {
        let mut h = History::new();
        for n in 1..=5 {
            let (next, due) =
                region_round(h, vec![((1., 1.), 0), ((8., 8.), 0)], vec![(8., 8.)], 4., 4);
            h = next;
            if n < 5 {
                assert!(due.is_empty())
            } else {
                assert_eq!(due, vec![((0, 0), 1, vec![0])]);
            }
        }
    }
    #[test]
    fn shared() {
        let mut r = vec![(1, vec![3; 10])];
        for i in 10..15 {
            r.push((i, vec![7, 8]))
        }
        assert_eq!(
            exchange_batches(r)[0],
            (vec![10, 11, 12, 13, 14], vec![7, 8])
        );
    }
    #[test]
    fn escape() {
        assert_eq!(escape_paths((0., 0.), vec![(1., 0.)], 1.5, false).len(), 2);
    }
    #[test]
    fn continuity() {
        assert!(!preserves_contacts(
            vec![vec![1, 2]],
            vec![vec![1, 3], vec![2, 4]]
        ));
        assert!(preserves_contacts(vec![vec![1, 2]], vec![vec![1, 2, 4]]));

    }
}
