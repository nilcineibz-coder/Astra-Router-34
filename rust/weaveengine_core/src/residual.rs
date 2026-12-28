//! Sparse fractional forecast over sampled, physically permitted layer paths.
//! A cut here covers the sampled alternatives only, never a proof of infeasibility.
use numpy::{PyReadonlyArray1, PyReadonlyArray2, PyReadwriteArray1};
use pyo3::prelude::*;
use std::collections::{BTreeMap, BTreeSet};

type Key = (usize, usize);
type Path = (f64, Vec<(usize, Vec<usize>)>);
type Data<'a> = (
    PyReadonlyArray1<'a, f64>,
    PyReadonlyArray1<'a, f64>,
    PyReadonlyArray2<'a, f64>,
    PyReadonlyArray1<'a, i64>,
);
#[derive(Default)]
struct Gate {
    mid: (f64, f64),
    shares: Vec<(usize, f64, f64)>,
}
impl Gate {
    fn forecast(&self, own: usize, pending: &BTreeSet<usize>) -> (f64, f64) {
        let (mut demand, mut protected) = (0., 0.);
        for &(w, d, p) in &self.shares {
            if w != own && pending.contains(&w) {
                demand += d;
                protected += p;
            }
        }
        (demand, protected)
    }
    fn price(
        &self,
        own: usize,
        mine: f64,
        pending: &BTreeSet<usize>,
        cap: f64,
        load: f64,
        pitch: f64,
    ) -> f64 {
        if cap <= 0. || !cap.is_finite() {
            return 0.;
        }
        let (d, c) = self.forecast(own, pending);
        if d <= 0. {
            return 0.;
        }
        let excess = ((load + mine + d - cap) / cap).max(0.);
        // Incremental overflow only: existing negotiation owns current overload.
        let base = ((load + mine - cap) / cap).max(0.);
        pitch * 4. * (excess * excess - base * base) * (1. + c / d)
    }
}
struct Demand {
    weight: f64,
    choices: Vec<(f64, Vec<Key>)>,
}
fn choices(mut paths: Vec<Path>) -> Vec<(f64, Vec<Key>)> {
    paths.retain(|p| p.0.is_finite());
    paths.sort_by(|a, b| a.0.total_cmp(&b.0));
    let mut unique = vec![];
    for (cost, pieces) in paths {
        let mut keys: Vec<_> = pieces
            .into_iter()
            .flat_map(|(l, ids)| ids.into_iter().map(move |g| (l, g)))
            .collect();
        keys.sort_unstable();
        keys.dedup();
        if !unique.iter().any(|(_, k)| k == &keys) {
            unique.push((cost.max(0.), keys))
        }
        if unique.len() == 5 {
            break;
        }
    }
    unique
}
// Minimum sampled cut of size one or two, represented by coverage masks.
// A pair matters only if neither member is a cut on its own.
fn distribute(d: &Demand, mut utilization: impl FnMut(Key) -> f64) -> BTreeMap<Key, (f64, f64)> {
    let mut coverage: BTreeMap<Key, u32> = BTreeMap::new();
    let mut weights = vec![];
    let min = d.choices[0].0;
    for (i, (cost, keys)) in d.choices.iter().enumerate() {
        let mut worst: f64 = 0.;
        for &k in keys {
            *coverage.entry(k).or_default() |= 1 << i;
            worst = worst.max(utilization(k));
        }
        let rel = (cost - min) / (min.max(1.));
        weights.push(1. / ((1. + rel).powi(2) * (1. + worst * worst)));
    }
    let total: f64 = weights.iter().sum();
    let all = (1 << weights.len()) - 1;
    let mut masks = [false; 32];
    for &mask in coverage.values() {
        masks[mask as usize] = true
    }
    coverage
        .into_iter()
        .map(|(k, m)| {
            let share = d.weight
                * weights
                    .iter()
                    .enumerate()
                    .filter(|(i, _)| m & (1 << i) != 0)
                    .map(|(_, w)| w)
                    .sum::<f64>()
                / total;
            let fraction = if m == all {
                1.
            } else if (1..all).any(|n| m | n == all && masks[n as usize]) {
                0.5
            } else {
                0.
            };
            (k, (share, share * fraction))
        })
        .collect()
}

#[pyclass]
#[derive(Default)]
pub struct ResidualFlow {
    paths: BTreeMap<usize, Demand>,
    pending: BTreeSet<usize>,
    layers: Vec<BTreeMap<usize, Gate>>,
    pitch: f64,
}
#[pymethods]
impl ResidualFlow {
    #[new]
    fn new(pitch: f64) -> Self {
        Self {
            pitch,
            ..Self::default()
        }
    }
    fn register(&mut self, w: usize, weight: f64, paths: Vec<Path>) {
        let options = choices(paths);
        if options.is_empty() {
            self.paths.remove(&w);
        } else {
            self.paths.insert(
                w,
                Demand {
                    weight,
                    choices: options,
                },
            );
        }
    }
    // Rotate over pending IDs so that persistently blocked wires cannot
    // monopolize the optional work. Use only a bounded sample every 5 rounds.
    fn probes(&self, round: usize) -> Vec<usize> {
        if round == 0 || round % 5 != 0 || self.pending.is_empty() {
            return vec![];
        }
        self.pending
            .iter()
            .copied()
            .cycle()
            .skip(((round / 5 - 1) * 8) % self.pending.len())
            .take(8.min(self.pending.len()))
            .collect()
    }
    fn waiting(&mut self, w: usize, on: bool) {
        if on {
            self.pending.insert(w);
        } else {
            self.pending.remove(&w);
        }
    }
    fn reset(&mut self, ids: Vec<usize>) {
        self.pending = ids.into_iter().collect();
    }
    fn refresh(&mut self, arrays: Vec<Data<'_>>) -> PyResult<(usize, usize, usize, usize, usize)> {
        let mut live = vec![];
        for (cap, load, mid, kind) in &arrays {
            live.push((
                cap.as_slice()?,
                load.as_slice()?,
                mid.as_array(),
                kind.as_slice()?,
            ));
        }
        let mut layers: Vec<BTreeMap<usize, Gate>> =
            (0..live.len()).map(|_| BTreeMap::new()).collect();
        let mut cuts = 0;
        let mut alternatives = 0;
        for (&w, d) in &self.paths {
            alternatives += d.choices.len();
            let shares = distribute(d, |(l, g)| {
                let Some((cap, load, _, _)) = live.get(l) else {
                    return 0.;
                };
                match (cap.get(g), load.get(g)) {
                    (Some(&c), Some(&v)) if c > 0. => v / c,
                    _ => 0.,
                }
            });
            for ((l, g), (v, p)) in shares {
                let Some((_, _, mid, kind)) = live.get(l) else {
                    continue;
                };
                if kind.get(g) != Some(&0) || g >= mid.nrows() || mid.ncols() < 2 {
                    continue;
                }
                let gate = layers[l].entry(g).or_default();
                gate.mid = (mid[[g, 0]], mid[[g, 1]]);
                gate.shares.push((w, v, p));
                if p == v {
                    cuts += 1
                }
            }
        }
        self.layers = layers;
        let gates = self.layers.iter().map(|l| l.len()).sum();
        let deficit = self
            .layers
            .iter()
            .enumerate()
            .map(|(l, m)| {
                m.iter()
                    .filter(|(g, gate)| {
                        let (c, o, _, _) = &live[l];
                        let (d, _) = gate.forecast(usize::MAX, &self.pending);
                        d > 0.
                            && c.get(**g)
                                .zip(o.get(**g))
                                .is_some_and(|(cap, load)| load + d > *cap + 1e-9)
                    })
                    .count()
            })
            .sum();
        Ok((self.paths.len(), alternatives, gates, cuts, deficit))
    }
    fn add(
        &self,
        layer: usize,
        wire: usize,
        weight: f64,
        arrays: Data<'_>,
        mut pen: PyReadwriteArray1<f64>,
    ) -> PyResult<()> {
        let Some(row) = self.layers.get(layer) else {
            return Ok(());
        };
        let (cap, load, mid, kind) = arrays;
        let (cap, load, mid, kind) = (
            cap.as_slice()?,
            load.as_slice()?,
            mid.as_array(),
            kind.as_slice()?,
        );
        let p = pen.as_slice_mut()?;
        let n = cap.len().min(load.len()).min(mid.nrows()).min(p.len());
        for (&i, g) in row {
            if i < n
                && mid.ncols() >= 2
                && kind.get(i) == Some(&0)
                && g.mid == (mid[[i, 0]], mid[[i, 1]])
            {
                p[i] += g.price(wire, weight, &self.pending, cap[i], load[i], self.pitch);
            }
        }
        Ok(())
    }
    // Preserve the global selection unless a new forecast makes a
    // lower-pressure alternative strictly better. Never reorder wires.
    fn reconsider(&self, chosen: usize, rows: Vec<(f64, f64, f64)>) -> PyResult<usize> {
        let Some(&(cost, previous, now)) = rows.get(chosen) else {
            return Err(pyo3::exceptions::PyValueError::new_err("invalid selection"));
        };
        if now <= previous + 1e-9 {
            return Ok(chosen);
        }
        let mut best = chosen;
        let mut score = cost + now;
        for (i, (base, old, price)) in rows.into_iter().enumerate() {
            // Only spend the additional congestion cost caused since selection.
            let gain = (now - previous) - (price - old);
            if price < now && gain > (base - cost).max(0.) && base + price + 1e-9 < score {
                score = base + price;
                best = i;
            }
        }
        Ok(best)
    }
    fn charge(
        &self,
        wire: usize,
        layer: usize,
        ids: Vec<usize>,
        cap: PyReadonlyArray1<f64>,
        load: PyReadonlyArray1<f64>,
    ) -> PyResult<f64> {
        let (cap, load) = (cap.as_slice()?, load.as_slice()?);
        let Some(d) = self.paths.get(&wire) else {
            return Ok(0.);
        };
        let Some(row) = self.layers.get(layer) else {
            return Ok(0.);
        };
        Ok(ids
            .into_iter()
            .filter_map(|i| {
                Some(row.get(&i)?.price(
                    wire,
                    d.weight,
                    &self.pending,
                    *cap.get(i)?,
                    *load.get(i)?,
                    self.pitch,
                ))
            })
            .sum())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn alternative_mass() {
        let d = Demand {
            weight: 2.,
            choices: choices(vec![
                (1., vec![(0, vec![1, 1, 2])]),
                (1., vec![(0, vec![1, 3])]),
            ]),
        };
        let r = distribute(&d, |_| 0.);
        assert_eq!(r[&(0, 1)], (2., 2.));
        assert_eq!(r[&(0, 2)], (1., 0.5));
        let busy = distribute(&d, |k| if k.1 == 2 { 1. } else { 0. });
        assert!(busy[&(0, 2)].0 < busy[&(0, 3)].0);
    }
    #[test]
    fn no_self_tax() {
        let gate = Gate {
            shares: vec![(7, 1., 1.)],
            ..Gate::default()
        };
        let wait = BTreeSet::from([7]);
        assert_eq!(gate.price(7, 1., &wait, 1., 0., 0.4), 0.);
        assert_eq!(gate.price(8, 1., &wait, 2., 0., 0.4), 0.);
        assert!(gate.price(8, 1., &wait, 1., 0., 0.4) > 0.);
    }
    #[test]
    fn multilayer_distinct() {
        let x = choices(vec![
            (1., vec![(0, vec![3])]),
            (2., vec![(0, vec![3])]),
            (3., vec![(1, vec![3])]),
        ]);
        assert_eq!(x.len(), 2);
        let r = distribute(
            &Demand {
                weight: 1.,
                choices: x,
            },
            |_| 0.,
        );
        assert!((r[&(0, 3)].0 + r[&(1, 3)].0 - 1.).abs() < 1e-9);
    }
}
