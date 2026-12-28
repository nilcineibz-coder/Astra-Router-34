//! Recurring physical conflicts guide only searches on the affected net.
//! All state is local to one worker; no modification of DRC, history or capacity.
use numpy::PyReadwriteArray1;
use pyo3::prelude::*;
use std::collections::BTreeMap;

type Point = (f64, f64);
type Ends = (Point, Point);
type Geometry = (i32, Point, Point);
type Gates = BTreeMap<(usize, usize), Geometry>;
type Paths = BTreeMap<(usize, i64), (i64, Vec<usize>)>;
type Conflict = (usize, String, Point, f64, f64, Vec<i64>);
type Key = (usize, i64, usize); // layer, net, gate
type Observations = BTreeMap<Key, (Ends, f64)>;
type Memory = BTreeMap<Key, (Ends, usize, u8, f64)>; // endpoints, last hit round, misses, toll
type Prices = BTreeMap<usize, BTreeMap<i64, Vec<(usize, Ends, f64)>>>;
type Report = (usize, usize, usize, usize, usize, f64);
const MAX_KEYS: usize = 2048;
const MAX_PER_NET_LAYER: usize = 8;
const EXPIRY: u8 = 3;

fn ends(&(kind, a, b): &Geometry) -> Option<Ends> {
    // 0 is a passable edge, never a terminal or a wall.
    if kind != 0 || a == b || ![a.0, a.1, b.0, b.1].iter().all(|v| v.is_finite()) {
        None
    } else {
        Some(if a < b { (a, b) } else { (b, a) })
    }
}

fn distance(p: Point, (a, b): Ends) -> f64 {
    let (dx, dy) = (b.0 - a.0, b.1 - a.1);
    let t = (((p.0 - a.0) * dx + (p.1 - a.1) * dy) / (dx * dx + dy * dy)).clamp(0., 1.);
    (p.0 - a.0 - t * dx).hypot(p.1 - a.1 - t * dy)
}

/// A long gate can cross a conflict far from its midpoint. Project onto
/// the whole edge. Duplicate witnesses count once per candidate, not as
/// repeated failures. Wire ids of via fragments may change after rewind.
fn collect(pitch: f64, conflicts: &[Conflict], paths: &Paths, gates: &Gates) -> Observations {
    let mut out = Observations::new();
    if !pitch.is_finite() || pitch <= 0. {
        return out;
    }
    for (layer, rule, at, actual, required, wires) in conflicts {
        if !matches!(
            rule.as_str(),
            "spacing" | "clearance" | "crossing" | "outline"
        ) || ![at.0, at.1, *actual, *required]
            .iter()
            .all(|v| v.is_finite())
            || (actual >= required && rule != "crossing")
        {
            continue;
        }
        let severity = ((required - actual) / pitch).clamp(0., 1.);
        for w in wires {
            let Some((net, path)) = paths.get(&(*layer, *w)) else {
                continue;
            };
            if *net < 0 {
                continue;
            }
            let nearest = path
                .iter()
                .filter_map(|&g| {
                    let geom = ends(gates.get(&(*layer, g))?)?;
                    let d = distance(*at, geom);
                    (d <= 4. * pitch).then_some((d, g, geom))
                })
                .min_by(|a, b| a.0.total_cmp(&b.0).then(a.1.cmp(&b.1)));
            if let Some((_, gate, geom)) = nearest {
                let hit = out.entry((*layer, *net, gate)).or_insert((geom, severity));
                hit.1 = hit.1.max(severity);
            }
        }
    }
    if out.len() > MAX_KEYS {
        let mut entries: Vec<_> = out.into_iter().collect();
        entries.sort_by(|a, b| b.1 .1.total_cmp(&a.1 .1).then(a.0.cmp(&b.0)));
        return entries.into_iter().take(MAX_KEYS).collect();
    }
    out
}

/// Validate observations against the restored live geometry. Gates may be
/// recycled by via removal or by restoring a different best snapshot.
fn update(
    round: usize,
    pitch: f64,
    history: Memory,
    hits: Observations,
    live: &Gates,
    previous: Option<usize>,
) -> (Memory, Prices, Report) {
    let observed = hits.len();
    let mut repeated = 0;
    let mut stale = 0;
    let mut next = Memory::new();
    if !pitch.is_finite() || pitch <= 0. {
        return (next, Prices::new(), (observed, 0, 0, 0, 0, 0.));
    }
    for (key @ (layer, _, gate), (edge, last, mut misses, mut charge)) in history {
        if live.get(&(layer, gate)).and_then(ends) != Some(edge) || last > round {
            stale += 1;
            continue;
        }
        if hits.get(&key).map(|(ends, _)| *ends) != Some(edge) && previous != Some(round) {
            misses = misses.saturating_add(1);
            charge *= 0.5;
        }
        if misses < EXPIRY {
            next.insert(key, (edge, last, misses, charge));
        }
    }
    for (key @ (layer, _, gate), (edge, severity)) in hits {
        if live.get(&(layer, gate)).and_then(ends) != Some(edge) {
            stale += 1;
            continue;
        }
        let entry = next.entry(key).or_insert((edge, round, 0, 0.));
        if entry.1 != round {
            repeated += 1;
            // Finite, deliberately weaker than blocking a passage. No charge
            // on first observation. The unit is the board's trace pitch in mm.
            entry.3 = (entry.3 + pitch * (1. + severity)).min(4. * pitch);
        }
        entry.1 = round;
        entry.2 = 0;
    }
    let mut entries: Vec<_> = next.into_iter().collect();
    entries.sort_by(|(ka, a), (kb, b)| a.2.cmp(&b.2).then(b.3.total_cmp(&a.3)).then(ka.cmp(kb)));
    entries.truncate(MAX_KEYS);
    let mut prices = Prices::new();
    let mut priced = 0;
    let mut peak = 0.0_f64;
    for &((layer, net, gate), (edge, _, _, charge)) in &entries {
        if charge <= 0. || !charge.is_finite() {
            continue;
        }
        let costs = prices.entry(layer).or_default().entry(net).or_default();
        if costs.len() < MAX_PER_NET_LAYER {
            costs.push((gate, edge, charge));
            peak = peak.max(charge);
            priced += 1;
        }
    }
    let report = (observed, repeated, priced, stale, entries.len(), peak);
    (entries.into_iter().collect(), prices, report)
}

fn overlay(penalty: &mut [f64], rows: &[(usize, Ends, f64)], current: &[Option<Geometry>]) {
    for (&(gate, edge, extra), geometry) in rows.iter().zip(current) {
        if geometry.as_ref().and_then(ends) == Some(edge) && extra.is_finite() && extra > 0. {
            if let Some(cell) = penalty.get_mut(gate) {
                *cell += extra;
            }
        }
    }
}

/// Pure entry points. The Python context keeps only serializable numbers,
/// tuples and maps. Live checkpoint state and geometry stay unmodified.
#[pyclass]
pub struct Feedback34;

#[pymethods]
impl Feedback34 {
    #[staticmethod]
    fn observe(pitch: f64, conflicts: Vec<Conflict>, paths: Paths, gates: Gates) -> Observations {
        collect(pitch, &conflicts, &paths, &gates)
    }

    #[staticmethod]
    #[pyo3(signature = (round, pitch, history, hits, live, previous=None))]
    fn commit(
        round: usize,
        pitch: f64,
        history: Memory,
        hits: Observations,
        live: Gates,
        previous: Option<usize>,
    ) -> (Memory, Prices, Report) {
        update(round, pitch, history, hits, &live, previous)
    }

    #[staticmethod]
    fn add(
        mut penalty: PyReadwriteArray1<'_, f64>,
        rows: Vec<(usize, Ends, f64)>,
        current: Vec<Option<Geometry>>,
    ) -> PyResult<()> {
        overlay(penalty.as_slice_mut()?, &rows, &current);
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const EDGE: Ends = ((0., 0.), (0., 20.));
    const POINT: Point = (0.05, 0.1);
    const GATE: Geometry = (0, EDGE.0, EDGE.1);
    const KEY: Key = (1, 7, 2);

    #[test]
    fn nearest_segment_not_midpoint_and_only_on_its_layer() {
        let conflicts = vec![(1, "spacing".into(), POINT, 0.1, 0.25, vec![4, 9])];
        let paths = Paths::from([((1, 4), (7, vec![1, 2, 3])), ((0, 9), (11, vec![2]))]);
        let gates = Gates::from([
            ((1, 1), (2, (0.05, 0.), (0.05, 1.))),
            ((1, 2), GATE),
            ((1, 3), (0, (0.2, 0.), (0.2, 0.2))),
            ((0, 2), GATE),
        ]);
        let observations = collect(0.25, &conflicts, &paths, &gates);
        assert_eq!(observations.len(), 1);
        assert_eq!(observations[&KEY].0, EDGE);
    }

    #[test]
    fn duplicates_do_not_create_recurrence_but_distinct_rounds_do() {
        let hits = Observations::from([(KEY, (EDGE, 0.1))]);
        let live = Gates::from([((1, 2), GATE)]);
        let mut memory = Memory::new();
        for round in [0, 0, 1, 2, 3, 4, 5] {
            let (m, prices, report) = update(round, 0.25, memory, hits.clone(), &live, Some(0));
            assert_eq!(prices.is_empty(), round == 0);
            assert_eq!(report.1, usize::from(round > 0));
            memory = m;
        }
        assert_eq!(memory[&KEY].3, 1.);
        for round in 6..=8 {
            let (m, _, _) = update(
                round,
                0.25,
                memory,
                Observations::new(),
                &live,
                Some(round - 1),
            );
            if round == 6 {
                assert_eq!(m[&KEY].3, 0.5);
            }
            memory = m;
        }
        assert!(memory.is_empty());
    }

    #[test]
    fn restored_or_reused_ids_require_matching_endpoints_and_type() {
        let prices = [(2, EDGE, 0.5)];
        let mut pen = [1.; 3];
        for changed in [
            None,
            Some((1, EDGE.0, EDGE.1)),
            Some((0, EDGE.0, (0., 11.))),
        ] {
            overlay(&mut pen, &prices, &[changed]);
        }
        assert_eq!(pen, [1.; 3]);
        overlay(&mut pen, &prices, &[Some((0, EDGE.1, EDGE.0))]);
        assert_eq!(pen, [1., 1., 1.5]);
    }

    #[test]
    fn bounded_and_deterministic() {
        let hits: Observations = (0..3000).map(|g| ((1, 7, g), (EDGE, 0.2))).collect();
        let live: Gates = (0..3000).map(|g| ((1, g), GATE)).collect();
        let (m, _, _) = update(1, 0.25, Memory::new(), hits.clone(), &live, None);
        assert_eq!(m.len(), MAX_KEYS);
        let (_, prices, _) = update(2, 0.25, m, hits, &live, Some(1));
        assert_eq!(prices[&1][&7].len(), MAX_PER_NET_LAYER);
        assert_eq!(prices[&1][&7][0].0, 0);
    }
}
