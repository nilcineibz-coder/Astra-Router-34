//! Native EasyEDA negotiation. Prices never relax a geometric constraint.
use numpy::PyReadwriteArray1;
use pyo3::prelude::*;
use std::collections::{BTreeMap, BTreeSet};

#[pyfunction]
pub fn marginal_excess(before: f64, added: f64, cap: f64) -> f64 {
    ((before + added - cap).max(0.) - (before - cap).max(0.)).max(0.)
}

#[pyclass]
pub struct Negotiation18 {
    bad: usize,
    cooldown: usize,
    target: usize,
    base: f64,
    dual: f64,
    alpha: f64,
    decay: f64,
    patience: usize,
    gain: f64,
    strikes: BTreeMap<(usize, usize), usize>,
}
#[pymethods]
impl Negotiation18 {
    #[new]
    fn new(target: usize, base: f64, alpha: f64, decay: f64, patience: usize, gain: f64) -> Self {
        Self {
            bad: 0,
            cooldown: 0,
            target,
            base,
            dual: 0.,
            alpha,
            decay,
            patience,
            gain,
            strikes: BTreeMap::new(),
        }
    }
    fn rollback_due(&mut self, now: usize, best: usize, improved: bool) -> bool {
        if self.patience == 0 {
            return false;
        }
        if improved
            || now <= best.saturating_mul(2).max(best.saturating_add(2))
            || self.cooldown > 0
        {
            self.bad = 0;
        } else {
            self.bad += 1;
        }
        self.cooldown = self.cooldown.saturating_sub(1);
        if self.bad < self.patience {
            return false;
        }
        self.bad = 0;
        self.cooldown = self.patience + 1;
        self.strikes.clear();
        true
    }
    fn price(&mut self, vias: usize) -> f64 {
        // Projected dual ascent, only on the movable via pool.
        let error = (vias as f64 - self.target as f64) / self.target.max(1) as f64;
        self.dual = (self.dual + self.gain * error.clamp(-1., 1.)).clamp(0., 1.);
        self.base * (1. + self.dual)
    }
    fn step(&self, present: f64, minimum: f64) -> f64 {
        minimum.max(self.alpha * present)
    }
    fn history(
        &mut self,
        layer: usize,
        mut values: PyReadwriteArray1<'_, f64>,
        over: Vec<(usize, usize)>,
        step: f64,
    ) -> PyResult<()> {
        let h = values.as_slice_mut()?;
        if over.iter().any(|(g, _)| *g >= h.len()) {
            return Err(pyo3::exceptions::PyIndexError::new_err(
                "gate outside history",
            ));
        }
        for v in h.iter_mut() {
            if *v > 0. {
                *v *= self.decay;
                if *v < 1e-7 {
                    *v = 0.
                }
            }
        }
        let mut next = BTreeMap::new();
        for (gate, excess) in over {
            let n = (self.strikes.get(&(layer, gate)).copied().unwrap_or(0) + 1).min(5);
            next.insert((layer, gate), n);
            h[gate] += step * (excess as f64) * (1. + 0.25 * (n - 1) as f64);
        }
        self.strikes.retain(|(l, _), _| *l != layer);
        self.strikes.extend(next);
        Ok(())
    }
}

// Only carry learned prices across a rewind when both endpoints match.
// Gate numbers can be recycled by the via triangulation.
type Coords = (f64, f64, f64, f64);
#[pyfunction]
pub fn carry_history(
    mut values: PyReadwriteArray1<'_, f64>,
    rows: Vec<(usize, Coords, Coords, f64)>,
) -> PyResult<()> {
    let h = values.as_slice_mut()?;
    for (i, old, new, price) in rows {
        if old == new || old == (new.2, new.3, new.0, new.1) {
            if let Some(v) = h.get_mut(i) {
                *v = v.max(price)
            }
        }
    }
    Ok(())
}

// Prioritize a small displacement chain that frees a shared passage.
// Directions and prices remain advisory. The cascade verifies the full copper.
pub fn triage(
    rows: Vec<(i64, Vec<i64>, BTreeSet<(usize, usize)>)>,
    protected: &BTreeSet<i64>,
) -> Vec<i64> {
    let mut demand = BTreeMap::new();
    for (_, owners, _) in &rows {
        for w in owners.iter().collect::<BTreeSet<_>>() {
            *demand.entry(*w).or_insert(0usize) += 1;
        }
    }
    let mut jobs = rows
        .into_iter()
        .map(|(id, owners, gates)| {
            let class = if gates.is_empty() {
                3
            } else if owners.is_empty() {
                0
            } else if owners.iter().any(|w| protected.contains(w)) {
                2
            } else {
                1
            };
            let shared = owners.iter().map(|w| demand[w]).max().unwrap_or(0);
            ((class, std::cmp::Reverse(shared), owners.len()), id)
        })
        .collect::<Vec<_>>();
    jobs.sort_by_key(|x| x.0);
    jobs.into_iter().map(|x| x.1).collect()
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn marginal_matches_delta() {
        for n in 0..20 {
            for w in 1..8 {
                let load = n as f64 / 2.;
                let weight = w as f64 / 4.;
                assert_eq!(
                    marginal_excess(load, weight, 3.) + (load - 3.).max(0.),
                    (load + weight - 3.).max(0.)
                );
            }
        }
    }
    #[test]
    fn rebound() {
        let mut c = Negotiation18::new(10, 80., 0.04, 0.95, 2, 0.5);
        assert!(!c.rollback_due(30, 10, false));
        assert!(!c.rollback_due(12, 10, false));
        assert!(!c.rollback_due(30, 10, false));
        assert!(c.rollback_due(30, 10, false));
        assert!(!c.rollback_due(30, 10, false));
        assert!(!c.rollback_due(30, 10, false));
        assert_eq!(c.price(20), 120.);
        assert_eq!(c.price(0), 80.);
        assert_eq!(c.step(100., 1.), 4.);
    }
    #[test]
    fn shared_first() {
        let g = BTreeSet::from([(0, 1)]);
        assert_eq!(
            triage(
                vec![
                    (1, vec![9], g.clone()),
                    (2, vec![8], g.clone()),
                    (3, vec![8], g)
                ],
                &BTreeSet::new()
            ),
            vec![2, 3, 1]
        );
    }
}
