//! Spatial ordering and rollback boundaries for final copper edits.
use super::*;
use std::collections::{BTreeMap, VecDeque};

type Cell = (usize, i32, i32);

pub(super) struct Batch {
    pub region: Cell,
    /// Each unit is indivisible. Parallel lanes may span more than one cell.
    pub units: Vec<Vec<usize>>,
}

pub(super) fn region_batches(
    traces: &[TraceInput],
    corridors: Option<&Corridors>,
    clearance: f64,
) -> Vec<Batch> {
    let pitch = region_pitch(clearance);
    let mut membership = Vec::with_capacity(traces.len());
    let mut pressure = BTreeMap::<Cell, usize>::new();
    let mut bends = Vec::with_capacity(traces.len());
    for trace in traces {
        let cells = visited(trace.1, &trace.6, pitch);
        for cell in &cells {
            *pressure.entry(*cell).or_default() += 1;
        }
        membership.push(cells);
        bends.push(angles(&trace.6).0);
    }
    let components = corridors.map_or_else(|| (0..traces.len()).collect(), |c| c.components());
    let mut units: BTreeMap<usize, Vec<usize>> = BTreeMap::new();
    for (i, component) in components.into_iter().enumerate() {
        if !traces[i].4 {
            units.entry(component).or_default().push(i);
        }
    }
    let mut locations: BTreeMap<Cell, Vec<Vec<usize>>> = BTreeMap::new();
    for mut group in units.into_values() {
        group.sort_by_key(|&i| (std::cmp::Reverse(bends[i]), traces[i].0));
        let location = group
            .iter()
            .flat_map(|&i| &membership[i])
            .min_by_key(|c| (std::cmp::Reverse(pressure[c]), **c))
            .unwrap();
        locations.entry(*location).or_default().push(group);
    }
    let mut regions: Vec<_> = locations.into_iter().collect();
    let priority = |group: &[usize]| group.iter().map(|&i| bends[i]).max().unwrap_or(0);
    regions.sort_by_key(|(cell, units)| {
        (
            std::cmp::Reverse(units.iter().map(|u| priority(u)).max().unwrap_or(0)),
            std::cmp::Reverse(pressure[cell]),
            *cell,
        )
    });
    let mut batches = Vec::new();
    for (region, mut units) in regions {
        units.sort_by_key(|u| (std::cmp::Reverse(priority(u)), traces[u[0]].0));
        for part in units.chunks(12) {
            batches.push(Batch {
                region,
                units: part.to_vec(),
            });
        }
    }
    batches
}

pub(super) fn region_pitch(clearance: f64) -> f64 {
    (32. * clearance).max(CELL)
}

/// Keep the region order and the atomic lane groups, but amortize each
/// independent whole-board audit across more than a single small cell.
/// The first region identifies the start of the batch in progress events.
pub(super) fn audit_batches(regions: Vec<Batch>) -> Vec<Batch> {
    let mut batches: Vec<Batch> = Vec::new();
    let mut count = 0;
    for region in regions {
        for unit in region.units {
            if batches.is_empty() || count + unit.len() > 1024 {
                batches.push(Batch {
                    region: region.region,
                    units: vec![],
                });
                count = 0;
            }
            count += unit.len();
            batches.last_mut().unwrap().units.push(unit);
        }
    }
    batches
}

pub(super) fn quality(m: &Metrics, quantum: f64) -> [i64; 9] {
    let grid = |value: f64| (value / quantum.max(EPS)).round() as i64;
    // Compare resolved changes only. Sampled fillets already count as one
    // bend; noise below the export grid must not buy another sweep.
    [
        m.9 as i64,
        (m.1 * 1e6).round() as i64,
        m.4 as i64,
        m.6 as i64,
        -(m.3 * 1e4).round() as i64,
        m.10.map_or(i64::MAX, grid),
        -grid(m.11),
        m.0 as i64,
        grid(m.8),
    ]
}

pub(super) fn axes(traces: &[TraceInput]) -> [f64; 5] {
    let mut lengths = [0.; 5];
    for trace in traces {
        for edge in trace.6.windows(2) {
            let v = sub(edge[1], edge[0]);
            let angle = v.1.atan2(v.0).to_degrees();
            let nearest = (angle / 45.).round();
            let slot = if (angle - 45. * nearest).abs() <= 1. {
                (nearest as i32).rem_euclid(4) as usize
            } else {
                4
            };
            lengths[slot] += norm(v);
        }
    }
    lengths
}

pub(super) fn visited(layer: usize, points: &[Point], pitch: f64) -> Vec<Cell> {
    let mut cells = Vec::new();
    for pair in points.windows(2) {
        let samples = (dist(pair[0], pair[1]) / pitch).ceil().max(1.) as usize;
        for n in 0..=samples {
            let p = add(
                pair[0],
                mul(sub(pair[1], pair[0]), n as f64 / samples as f64),
            );
            cells.push((
                layer,
                (p.0 / pitch).floor() as i32,
                (p.1 / pitch).floor() as i32,
            ));
        }
    }
    cells.sort_unstable();
    cells.dedup();
    cells
}

pub(super) fn neighbours(
    traces: &[TraceInput],
    touched: &HashSet<usize>,
    mut cells: HashSet<Cell>,
    clearance: f64,
) -> HashSet<usize> {
    let pitch = region_pitch(clearance);
    let mut changed = HashSet::new();
    for &i in touched {
        cells.extend(visited(traces[i].1, &traces[i].6, pitch));
    }
    for (layer, x, y) in cells {
        for dx in -1..=1 {
            for dy in -1..=1 {
                changed.insert((layer, x + dx, y + dy));
            }
        }
    }
    (0..traces.len())
        .filter(|&i| {
            visited(traces[i].1, &traces[i].6, pitch)
                .iter()
                .any(|cell| changed.contains(cell))
        })
        .collect()
}

/// Probe whole units first, then bisect a rejected batch of independent
/// units. None signals expiry. Every accepted subset is immediately durable.
pub(super) fn salvage<E>(
    units: &[Vec<usize>],
    mut test: impl FnMut(&[Vec<usize>]) -> Result<Option<bool>, E>,
) -> Result<Vec<usize>, E> {
    // Check both halves before descending into a rejected one. An expensive
    // conflict near the start must not starve unrelated edits at the end.
    let mut pending = VecDeque::from([units]);
    let mut accepted = Vec::new();
    while let Some(batch) = pending.pop_front() {
        if batch.is_empty() {
            continue;
        }
        match test(batch)? {
            None => break,
            Some(true) => accepted.extend(batch.iter().flatten().copied()),
            Some(false) if batch.len() > 1 => {
                let (left, right) = batch.split_at(batch.len() / 2);
                pending.push_back(left);
                pending.push_back(right);
            }
            Some(false) => {}
        }
    }
    Ok(accepted)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn worst_region_first_and_revisit_neighbours_on_old_and_new_routes() {
        let wire = |id, layer, path: Vec<Point>| {
            (id, layer, id, 0.2, false, false, path, (None, None), None)
        };
        let traces = vec![
            wire(1, 0, vec![(0., 0.), (1., 0.)]),
            wire(2, 0, vec![(40., 0.), (41., 1.), (42., 0.), (43., 1.)]),
            wire(3, 0, vec![(41., 2.), (43., 2.)]),
            wire(4, 1, vec![(41., 2.), (43., 2.)]),
        ];
        assert_eq!(region_batches(&traces, None, 0.2)[0].units[0], vec![1]);
        let old = visited(0, &[(0., 0.), (1., 0.)], region_pitch(0.2));
        let affected = neighbours(&traces, &HashSet::from([1]), old.into_iter().collect(), 0.2);
        assert_eq!(affected, HashSet::from([0, 1, 2]));
    }

    #[test]
    fn salvage_checks_the_other_half_before_chasing_one_bad_edit() {
        let units: Vec<_> = (0..8).map(|i| vec![i]).collect();
        let mut budget = 3;
        let saved = salvage::<()>(&units, |batch| {
            if budget == 0 {
                return Ok(None);
            }
            budget -= 1;
            Ok(Some(!batch.iter().flatten().any(|&id| id == 0)))
        })
        .unwrap();
        assert_eq!(saved, [4, 5, 6, 7]);
    }

    #[test]
    fn salvage_keeps_coupled_edits_together_and_stops_at_deadline() {
        let input = vec![vec![1, 2], vec![3], vec![4]];
        let mut tried = Vec::new();
        let saved = salvage::<()>(&input, |batch| {
            let wires: Vec<_> = batch.iter().flatten().copied().collect();
            assert_eq!(wires.contains(&1), wires.contains(&2));
            tried.push(wires.clone());
            Ok(if wires == [4] {
                None
            } else {
                Some(!wires.contains(&3))
            })
        })
        .unwrap();
        assert_eq!(saved, vec![1, 2]);
        assert_eq!(tried.last().unwrap(), &[4]);
    }
}
