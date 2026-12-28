//! One bounded dependency record per pending connection, local to a negotiation.
use pyo3::prelude::*;
use std::collections::{BTreeSet, HashMap};
type Gate = (usize, usize);
type Point = (f64, f64);
type Cell = (i32, i32);
type Observation = (Gate, Point, f64, f64, f64, Vec<i64>);
const REVIEW: usize = 10;
const MAX_GATES: usize = 32;

#[derive(PartialEq, Debug)]
struct Version {
    centre: Point,
    load: f64,
    capacity: f64,
    price: i64,
    occupants: Vec<i64>,
}
struct Blocked {
    gates: Vec<(Gate, Version)>,
    nearby: Vec<(Cell, u64)>,
    tries: usize,
}
#[pyclass]
#[derive(Default)]
struct RetryMemory {
    pending: HashMap<usize, Blocked>,
    via_cells: HashMap<Cell, u64>,
    pitch: f64,
}
impl RetryMemory {
    fn cell(&self, p: Point) -> Cell {
        (
            (p.0 / self.pitch).floor() as i32,
            (p.1 / self.pitch).floor() as i32,
        )
    }
    fn version(row: Observation) -> (Gate, Version) {
        let (gate, centre, load, capacity, hist, occupants) = row;
        let price = (hist.max(0.).ln_1p() * 5.).floor() as i64;
        (
            gate,
            Version {
                centre,
                load,
                capacity,
                price,
                occupants,
            },
        )
    }
}
#[pymethods]
impl RetryMemory {
    #[new]
    fn new() -> Self {
        Self::default()
    }
    fn begin(
        &mut self,
        round: usize,
        pending: BTreeSet<usize>,
        vias: Vec<(i64, Point)>,
        pitch: f64,
        reset: bool,
    ) -> bool {
        let full = reset || round % REVIEW == 0;
        if full {
            self.pending.clear();
        }
        self.pending.retain(|k, _| pending.contains(k));
        self.pitch = pitch.max(1e-6);
        self.via_cells.clear();
        for (id, p) in vias {
            let cell = self.cell(p);
            let token = (id as u64).wrapping_mul(0x9e3779b97f4a7c15)
                ^ p.0.to_bits().rotate_left(21)
                ^ p.1.to_bits();
            *self.via_cells.entry(cell).or_default() ^= token;
        }
        full
    }
    fn watched(&self) -> Vec<Gate> {
        self.pending
            .values()
            .flat_map(|r| r.gates.iter().map(|x| x.0))
            .collect::<BTreeSet<_>>()
            .into_iter()
            .collect()
    }
    fn sleeping(&mut self, rows: Vec<Observation>) -> Vec<usize> {
        let live: HashMap<_, _> = rows.into_iter().map(Self::version).collect();
        let mut sleep = vec![];
        self.pending.retain(|&w, r| {
            let stable = r.gates.iter().all(|(g, v)| live.get(g) == Some(v))
                && r.nearby
                    .iter()
                    .all(|(c, v)| self.via_cells.get(c).copied().unwrap_or(0) == *v);
            if stable && r.tries >= 2 {
                sleep.push(w);
            }
            stable
        });
        sleep.sort_unstable();
        sleep
    }
    fn remember(&mut self, w: usize, rows: Vec<Observation>, points: Vec<Point>) {
        let tries = self.pending.remove(&w).map_or(1, |r| r.tries + 1);
        let mut gates: Vec<_> = rows.into_iter().map(Self::version).collect();
        gates.sort_by_key(|(_, v)| (v.occupants.is_empty(), v.load < v.capacity));
        gates.truncate(MAX_GATES);
        let mut cells = BTreeSet::new();
        for point in points
            .into_iter()
            .chain(gates.iter().take(4).map(|(_, v)| v.centre))
        {
            let (x, y) = self.cell(point);
            for dx in -1..=1 {
                for dy in -1..=1 {
                    cells.insert((x + dx, y + dy));
                }
            }
        }
        let nearby = cells
            .into_iter()
            .map(|c| (c, self.via_cells.get(&c).copied().unwrap_or(0)))
            .collect();
        self.pending.insert(
            w,
            Blocked {
                gates,
                nearby,
                tries,
            },
        );
    }
    fn clear(&mut self) {
        self.pending.clear();
    }
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<RetryMemory>()
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn wake_on_local_change() {
        let row = ((0, 3), (1., 1.), 1., 1., 1., vec![7]);
        for kind in 0..6 {
            let mut r = RetryMemory::new();
            for round in 1..=2 {
                r.begin(round, BTreeSet::from([9]), vec![], 1., false);
                assert!(r.sleeping(vec![row.clone()]).is_empty());
                r.remember(9, vec![row.clone()], vec![]);
            }
            let mut now = row.clone();
            if kind == 1 {
                now.5 = vec![8];
            }
            if kind == 2 {
                now.4 = 10.;
            }
            if kind == 3 {
                now.3 = 2.;
            }
            let p = if kind == 4 { (1., 1.) } else { (50., 50.) };
            r.begin(
                if kind == 5 { 10 } else { 3 },
                BTreeSet::from([9]),
                vec![(11, p)],
                1.,
                false,
            );
            assert_eq!(
                r.sleeping(vec![now]),
                if kind == 0 { vec![9] } else { vec![] }
            );
        }
    }
}
