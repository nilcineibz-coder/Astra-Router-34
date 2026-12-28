//! Locate bounded recovery windows and single exits from terminal collars.
use numpy::{PyReadonlyArray1, PyReadonlyArray2};
use pyo3::prelude::*;
use std::cmp::Reverse;
use std::collections::HashSet;

type Point = (f64, f64);
type Connection = (i64, Point, Point, usize, bool);
type Region = (i64, [f64; 4], Vec<i64>);
type Blockage = (i64, Point, Option<f64>, usize, bool);
type Priority = (i64, usize, Option<f64>, usize);

/// Other distinct arrivals already returned by a layer search, in increasing
/// cost order. Ties retain the search traversal order.
#[pyfunction]
pub fn regional_arrival_order(costs: Vec<f64>, failed: usize) -> Vec<usize> {
    let mut order: Vec<_> = (0..costs.len()).filter(|&index| index != failed).collect();
    order.sort_by(|&a, &b| costs[a].total_cmp(&costs[b]));
    order
}

const VIA_RADII: [f64; 12] = [0.25, 0.5, 0.75, 1., 1.25, 1.5, 2., 3., 4., 6., 8., 10.];

/// A through via may land close to an edge on a layer that neither
/// search used. Try a bounded neighbourhood of that site, smallest
/// displacement first. The radius is tied to the map's insertion tolerance.
fn nearby_sites(at: Point, least: f64, apart: f64, occupied: &[Point]) -> Vec<Point> {
    let mut samples = Vec::new();
    for scale in VIA_RADII {
        for i in 0..24 {
            let (dy, dx) = (i as f64 * std::f64::consts::TAU / 24.).sin_cos();
            let x = at.0 + scale * least * dx;
            let y = at.1 + scale * least * dy;
            if occupied.iter().all(|&(a, b)| (x - a).hypot(y - b) >= apart) {
                samples.push((x, y));
            }
        }
    }
    samples
}

/// Return a single atomic set of edits to *new* vias. The caller tests the
/// same layer maps, corner loads and exact clearance regions as the search.
/// Every other proposed via, including any already moved, reserves its space.
#[pyfunction]
pub fn regional_retry_vias(
    mut fresh: Vec<(usize, Point, f64)>,
    taken: PyReadonlyArray2<'_, f64>,
    least: f64,
    apart: f64,
    validate: &Bound<'_, PyAny>,
) -> PyResult<Vec<(usize, Point)>> {
    let occupied = taken.as_array();
    if occupied.ncols() != 2 || !(least > 0. && apart > 0.) {
        return Err(crate::invalid("invalid regional via parameters"));
    }
    let mut edits = Vec::new();
    for i in 0..fresh.len() {
        let (joint, at, room) = fresh[i];
        if room >= least {
            continue;
        }
        let reach = apart + VIA_RADII[VIA_RADII.len() - 1] * least;
        let mut neighbours: Vec<_> = occupied
            .outer_iter()
            .filter(|p| (p[0] - at.0).abs() <= reach && (p[1] - at.1).abs() <= reach)
            .map(|p| (p[0], p[1]))
            .collect();
        neighbours.extend(fresh.iter().filter(|p| p.0 != joint).map(|p| p.1));
        let samples = nearby_sites(at, least, apart, &neighbours);
        if samples.is_empty() {
            return Ok(Vec::new());
        }
        let selected: Option<usize> = validate.call1((joint, &samples))?.extract()?;
        let Some(&point) = selected.and_then(|k| samples.get(k)) else {
            return Ok(Vec::new());
        };
        fresh[i].1 = point;
        edits.push((joint, point));
    }
    Ok(edits)
}

/// Only a third independent owner at the very same gate justifies a
/// three-blocker trial. Incidental crossings retain the usual two-cut limit.
#[pyfunction]
pub fn regional_cut_limit(confirmed_roots: Vec<i64>) -> usize {
    if confirmed_roots.into_iter().collect::<HashSet<_>>().len() >= 3 {
        3
    } else {
        2
    }
}

/// A crossing on another layer cannot release this gate. Use stable wire IDs
/// to select the same trials regardless of how the geometry was serialised.
#[pyfunction]
pub fn regional_crossings(
    strokes: Vec<(i64, usize)>,
    owners: Vec<i64>,
    layer: Option<usize>,
) -> Vec<i64> {
    let owners: HashSet<_> = owners.into_iter().collect();
    let mut wires: Vec<i64> = strokes
        .into_iter()
        .filter(|&(_, at)| layer.is_none_or(|wanted| wanted == at))
        .map(|(wire, _)| wire)
        .collect();
    wires.sort_unstable_by_key(|wire| (!owners.contains(wire), *wire));
    wires
}

/// Choose the connected part of this stroke at the observed choke. Preserve
/// every other visit to the window. Keep a useful length at each new splice.
#[pyfunction]
pub fn regional_cut_interval(
    spans: Vec<(f64, f64, f64)>,
    length: f64,
    width: f64,
) -> Option<(f64, f64)> {
    const EPS: f64 = 1e-9;
    let &(start, end, _) = spans
        .iter()
        .min_by(|a, b| a.2.total_cmp(&b.2).then_with(|| a.0.total_cmp(&b.0)))?;
    let start = if start <= EPS { 0. } else { start };
    let end = if length - end <= EPS { length } else { end };
    (end - start >= width
        && (start == 0. || start >= width)
        && (end == length || length - end >= width))
        .then_some((start, end))
}

/// Pick separated contacts on a legal island. A blocked straight approach can
/// still be reached by the local router around the obstacle or from another layer.
#[pyfunction]
pub fn regional_landing_points(
    origin: Point,
    mut contacts: Vec<(Point, bool)>,
    pitch: f64,
    limit: usize,
) -> Vec<(Point, bool)> {
    let distance = |a: Point, b: Point| (a.0 - b.0).hypot(a.1 - b.1);
    contacts.sort_unstable_by(|&(a, blocked_a), &(b, blocked_b)| {
        blocked_a
            .cmp(&blocked_b)
            .then_with(|| distance(origin, a).total_cmp(&distance(origin, b)))
            .then_with(|| a.0.total_cmp(&b.0))
            .then_with(|| a.1.total_cmp(&b.1))
    });
    let mut selected: Vec<(Point, bool)> = Vec::new();
    let Some(&(first, _)) = contacts.first() else {
        return selected;
    };
    let span = contacts
        .iter()
        .map(|&(p, _)| distance(p, first))
        .fold(0., f64::max);
    let separation = pitch.max(span / limit.max(1) as f64);
    for entry in contacts {
        if selected.len() == limit {
            break;
        }
        if selected
            .iter()
            .all(|&(p, _)| distance(p, entry.0) >= separation.max(1e-9))
        {
            selected.push(entry);
        }
    }
    selected
}

/// Count each blocked root once per window. Rank by shared demand, then usable
/// capacity in connection widths, recurrence, and stable connection ID.
#[pyfunction]
pub fn congested_regions(blockages: Vec<Blockage>, radius: f64) -> Vec<Priority> {
    let mut rows = Vec::new();
    for &(wire, center, _, _, _) in blockages.iter().filter(|row| row.4) {
        let mut distinct = HashSet::new();
        let mut capacity: Option<f64> = None;
        let mut recurrence = 0;
        for &(root, point, available, repeated, _) in &blockages {
            if (point.0 - center.0).hypot(point.1 - center.1) <= radius && distinct.insert(root) {
                if let Some(available) = available {
                    capacity = Some(capacity.map_or(available, |old| old.min(available)));
                }
                recurrence += repeated;
            }
        }
        rows.push((wire, distinct.len(), capacity, recurrence));
    }
    rows.sort_by(|a, b| {
        b.1.cmp(&a.1)
            .then_with(|| {
                a.2.unwrap_or(f64::INFINITY)
                    .total_cmp(&b.2.unwrap_or(f64::INFINITY))
            })
            .then_with(|| b.3.cmp(&a.3))
            .then_with(|| a.0.cmp(&b.0))
    });
    rows
}

#[pyfunction]
pub fn regional_via_positions(at: Point, away: Point, span: f64) -> Vec<Point> {
    let length = away.0.hypot(away.1);
    if length <= 1e-9 || span <= 0. {
        return Vec::new();
    }
    let (x, y) = (away.0 / length, away.1 / length);
    // Start with a lateral opening; a slanted shift can miss a pad or a drill
    // that blocks the direct move while leaving the original passage usable.
    [
        (1., 0.),
        (-1., 0.),
        (0.75, 0.65),
        (0.75, -0.65),
        (-0.75, 0.65),
        (-0.75, -0.65),
    ]
    .into_iter()
    .map(|(across, along)| {
        (
            at.0 + span * (across * x - along * y),
            at.1 + span * (across * y + along * x),
        )
    })
    .collect()
}

fn region(connections: &[Connection], padding: f64, max_span: f64, limit: usize) -> Option<Region> {
    let bounds = |a: Point, b: Point| {
        [
            a.0.min(b.0) - padding,
            a.1.min(b.1) - padding,
            a.0.max(b.0) + padding,
            a.1.max(b.1) + padding,
        ]
    };
    let mut stalled: Vec<_> = connections.iter().filter(|c| c.3 >= 2).collect();
    stalled.sort_by_key(|c| (Reverse(c.3), c.0));
    for &(wire, a, b, _, _) in stalled {
        let area = bounds(a, b);
        if (area[2] - area[0]).max(area[3] - area[1]) > max_span {
            continue;
        }
        let inside = |p: Point| {
            (area[0] + padding / 2. ..=area[2] - padding / 2.).contains(&p.0)
                && (area[1] + padding / 2. ..=area[3] - padding / 2.).contains(&p.1)
        };
        let mut peers: Vec<_> = connections
            .iter()
            .filter(|c| c.0 != wire && inside(c.1) && inside(c.2))
            .collect();
        peers.sort_by_key(|c| (!c.4, Reverse(c.3), c.0));
        return Some((
            wire,
            area,
            peers.into_iter().take(limit).map(|c| c.0).collect(),
        ));
    }
    None
}

#[pyfunction]
pub fn regional_window(
    connections: Vec<Connection>,
    padding: f64,
    max_span: f64,
    limit: usize,
) -> Option<Region> {
    region(&connections, padding, max_span, limit)
}

/// Each collar reports zero, one, or at least two usable outgoing gates.
#[pyfunction]
pub fn regional_exit_gates(
    triangle_edges: PyReadonlyArray2<'_, i64>,
    edge_triangles: PyReadonlyArray2<'_, i64>,
    kinds: PyReadonlyArray1<'_, i64>,
    centers: PyReadonlyArray2<'_, f64>,
    capacities: PyReadonlyArray1<'_, f64>,
    collars: Vec<(i64, Point, f64, f64, Vec<usize>)>,
) -> PyResult<Vec<(i64, Vec<usize>)>> {
    let tri = triangle_edges.as_array();
    let adjacency = edge_triangles.as_array();
    let centers = centers.as_array();
    let kinds = kinds.as_slice()?;
    let capacities = capacities.as_slice()?;
    if tri.ncols() != 3
        || adjacency.dim() != (kinds.len(), 2)
        || centers.dim() != (tri.nrows(), 2)
        || capacities.len() != kinds.len()
    {
        return Err(crate::invalid("invalid terminal collar tables"));
    }
    let mut result = Vec::with_capacity(collars.len());
    for (pad, (x, y), radius, weight, starts) in collars {
        let mut pending = Vec::new();
        let mut seen = HashSet::new();
        let mut gates = Vec::with_capacity(2);
        for edge in starts {
            if edge >= kinds.len() {
                continue;
            }
            for &t in adjacency.row(edge) {
                if t >= 0 && (t as usize) < tri.nrows() && seen.insert(t) {
                    pending.push(t);
                }
            }
        }
        while let Some(t) = pending.pop() {
            for &edge in tri.row(t as usize) {
                let e = edge as usize;
                if e >= kinds.len() || kinds[e] != 0 || capacities[e] + 1e-9 < weight {
                    continue;
                }
                let a = adjacency[[e, 0]];
                let next = if a == t { adjacency[[e, 1]] } else { a };
                if next < 0 || next as usize >= tri.nrows() || seen.contains(&next) {
                    continue;
                }
                let n = next as usize;
                if (centers[[n, 0]] - x).hypot(centers[[n, 1]] - y) > radius {
                    if !gates.contains(&e) {
                        gates.push(e);
                    }
                    if gates.len() == 2 {
                        pending.clear();
                        break;
                    }
                } else if seen.insert(next) {
                    pending.push(next);
                }
            }
        }
        result.push((pad, gates));
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn nearby_sites_respect_drill_pitch_and_prefer_short_displacements() {
        let origin = (1., 2.);
        let neighbour = (1.8, 2.);
        let samples = nearby_sites(origin, 0.02, 0.8, &[neighbour]);
        assert!(!samples.is_empty());
        let mut previous = 0.;
        for (x, y) in samples {
            let radius = (x - origin.0).hypot(y - origin.1);
            assert!(radius > 0. && radius <= 0.2 + 1e-12 && radius + 1e-12 >= previous);
            assert!((x - neighbour.0).hypot(y - neighbour.1) >= 0.8);
            previous = radius;
        }
        assert!(nearby_sites(origin, 0.02, 0.8, &[origin]).is_empty());
    }

    #[test]
    fn third_cut_requires_three_distinct_owners_and_equal_arrivals_are_stable() {
        assert_eq!(regional_cut_limit(vec![7, 7, 11]), 2);
        assert_eq!(regional_cut_limit(vec![7, 10, 11]), 3);
        assert_eq!(regional_arrival_order(vec![3., 2., 1., 2.], 2), vec![1, 3, 0]);
    }

    #[test]
    fn a_reentering_stroke_keeps_the_visit_away_from_the_choke() {
        let visits = vec![(0., 5., 3.), (8., 12., 0.)];
        assert_eq!(regional_cut_interval(visits, 12., 0.2), Some((8., 12.)));
        assert_eq!(
            regional_cut_interval(vec![(0.05, 5., 0.), (8., 12., 3.)], 12., 0.2),
            None
        );
    }

    #[test]
    fn prefer_clear_and_distinct_landing_points_then_keep_blocked_detours() {
        let contacts = vec![
            ((1., 0.), true),
            ((3., 0.), false),
            ((3., 0.1), false),
            ((5., 3.), false),
            ((3., 0.), false),
        ];
        let choices = regional_landing_points((0., 0.), contacts.clone(), 1., 4);
        assert_eq!(
            choices,
            vec![((3., 0.), false), ((5., 3.), false), ((1., 0.), true)]
        );
        assert_eq!(
            choices,
            regional_landing_points((0., 0.), contacts.into_iter().rev().collect(), 1., 4)
        );
    }

    #[test]
    fn selects_retries_and_only_peers_inside_the_window() {
        let actual = region(
            &[
                (1, (2., 3.), (5., 5.), 4, false),
                (2, (2., 2.5), (4., 3.), 0, true),
                (3, (2., 3.), (40., 5.), 8, false),
                (4, (2., 3.), (5., 5.), 0, false),
            ],
            2.,
            12.,
            1,
        )
        .unwrap();
        assert_eq!(actual, (1, [0., 1., 7., 7.], vec![2]));
    }
}
#[test]
fn shared_bottlenecks_precede_isolated_failures_then_capacity_breaks_ties() {
    let rows = vec![
        (1, (0., 0.), Some(0.), 20, true),
        (2, (8., 0.), Some(0.8), 4, true),
        (3, (8., 1.), Some(0.6), 4, false),
        (4, (16., 0.), Some(0.2), 1, true),
        (5, (16., 1.), Some(0.2), 1, false),
    ];
    let ranked = congested_regions(rows.clone(), 2.);
    assert_eq!(
        ranked,
        vec![
            (4, 2, Some(0.2), 2),
            (2, 2, Some(0.6), 8),
            (1, 1, Some(0.), 20)
        ]
    );
    assert_eq!(
        congested_regions(rows.into_iter().rev().collect(), 2.),
        ranked
    );
}
