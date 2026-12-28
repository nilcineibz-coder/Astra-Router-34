//! Manual edit proposals in board mm. All rows belong to one copper layer.
//! This module never commits geometry. Each complete batch must still pass
//! the editor's connectivity, clearance, self-intersection and sweep checks.
use crate::manual30::manual_path;
use pyo3::prelude::*;
use std::collections::{BTreeMap, BTreeSet};

type Pt = (f64, f64);
type Path = Vec<Pt>;
type Row = (i64, i64, f64, Path, bool); // id, net, width, points, locked
type Batch = Vec<(i64, Path)>;
type Selection = (i64, usize, bool); // true = vertex, false = edge
const EPS: f64 = 1e-9;

fn sub(a: Pt, b: Pt) -> Pt {
    (a.0 - b.0, a.1 - b.1)
}
fn add(a: Pt, b: Pt) -> Pt {
    (a.0 + b.0, a.1 + b.1)
}
fn mul(a: Pt, s: f64) -> Pt {
    (a.0 * s, a.1 * s)
}
fn dot(a: Pt, b: Pt) -> f64 {
    a.0 * b.0 + a.1 * b.1
}
fn length(d: Pt) -> f64 {
    d.0.hypot(d.1)
}
fn finite(p: Pt) -> bool {
    p.0.is_finite() && p.1.is_finite()
}
fn rounded(p: Pt, grid: f64) -> Pt {
    if grid > 0. {
        ((p.0 / grid).round() * grid, (p.1 / grid).round() * grid)
    } else {
        p
    }
}
fn octilinear(d: Pt) -> bool {
    d.0.abs() < EPS || d.1.abs() < EPS || (d.0.abs() - d.1.abs()).abs() < EPS
}
fn valid(path: &[Pt]) -> bool {
    path.len() >= 2
        && path.iter().copied().all(finite)
        && path.windows(2).all(|s| length(sub(s[0], s[1])) > EPS)
        && path.windows(3).all(|s| {
            let u = sub(s[1], s[0]);
            let v = sub(s[2], s[1]);
            dot(u, v) > (-1.0 + 1e-12) * length(u) * length(v)
        })
}

/// A round-ended stroke fits in a convex rectangular window iff both end
/// disks fit. The test is inclusive, regardless of direction of the drag.
#[pyfunction]
pub fn edit307_box(rows: Vec<Row>, a: Pt, b: Pt) -> Vec<(i64, usize)> {
    if !finite(a) || !finite(b) {
        return vec![];
    }
    let mut result = BTreeSet::new();
    for (id, _, width, path, _) in rows {
        if !width.is_finite() || width <= 0. {
            continue;
        }
        let r = width * 0.5;
        let inside = |&(x, y): &Pt| {
            x - r >= a.0.min(b.0) - EPS
                && x + r <= a.0.max(b.0) + EPS
                && y - r >= a.1.min(b.1) - EPS
                && y + r <= a.1.max(b.1) + EPS
        };
        for (i, s) in path.windows(2).enumerate() {
            if inside(&s[0]) && inside(&s[1]) && length(sub(s[1], s[0])) > EPS {
                result.insert((id, i));
            }
        }
    }
    result.into_iter().collect()
}

#[pyfunction]
pub fn edit307_insert(mut points: Path, segment: usize, target: Pt, grid: f64) -> Path {
    if !finite(target)
        || !grid.is_finite()
        || grid < 0.
        || segment >= points.len().saturating_sub(1)
    {
        return vec![];
    }
    let start = points[segment];
    let dir = sub(points[segment + 1], start);
    let t = dot(sub(target, start), dir) / dot(dir, dir);
    if !(t > 0. && t < 1.) {
        return vec![];
    }
    let p = rounded(add(start, mul(dir, t)), grid);
    if points.iter().any(|&q| length(sub(q, p)) <= EPS) {
        return vec![];
    }
    points.insert(segment + 1, p);
    if valid(&points) {
        points
    } else {
        vec![]
    }
}

/// The caller checks the lock of the target handle before invoking this.
/// Do not silently add a different handle when removing one in 45° mode.
#[pyfunction]
pub fn edit307_remove(mut points: Path, vertex: usize, mode: &str) -> Path {
    if vertex == 0
        || vertex >= points.len().saturating_sub(1)
        || !matches!(mode, "free" | "smart" | "45")
        || (mode == "45" && !octilinear(sub(points[vertex + 1], points[vertex - 1])))
    {
        return vec![];
    }
    points.remove(vertex);
    if valid(&points) {
        points
    } else {
        vec![]
    }
}

/// Snap to a row or column of via centres. The anchor list excludes the
/// moving via. Never jump onto an anchor or outside the cursor tolerance.
#[pyfunction]
pub fn edit307_snap(point: Pt, anchors: Vec<Pt>, snap: f64) -> (Pt, bool) {
    if !finite(point) || !snap.is_finite() || snap <= 0. {
        return (point, false);
    }
    let mut axes = [(f64::INFINITY, f64::INFINITY, 0.); 2];
    for &p in &anchors {
        if !finite(p) {
            continue;
        }
        let (x, y) = sub(p, point);
        for (i, (dx, dy)) in [(x, y), (y, x)].into_iter().enumerate() {
            let key = (dx.abs(), dy.abs(), dx);
            if dx.abs() <= snap
                && dy.abs() > snap
                && dy.abs() <= (snap * 40.).max(10.)
                && key < axes[i]
            {
                axes[i] = key;
            }
        }
    }
    let dx = axes[0].2;
    let dy = axes[1].2;
    let mut shifts = [(dx, dy), (dx, 0.), (0., dy)];
    if axes[1] < axes[0] {
        shifts.swap(1, 2);
    }
    for d in shifts {
        let target = add(point, d);
        if length(d) > EPS
            && length(d) <= snap + EPS
            && !anchors.iter().any(|&p| length(sub(p, target)) <= EPS)
        {
            return (target, true);
        }
    }
    (point, false)
}

struct Plan<'a> {
    row: &'a Row,
    movable: Vec<bool>,
    edges: Vec<bool>,
}

fn plans<'a>(
    rows: &'a [Row],
    selected: &[Selection],
    locks: &[(i64, usize)],
) -> Option<BTreeMap<i64, Plan<'a>>> {
    let mut refs = BTreeMap::new();
    for row in rows {
        if refs.insert(row.0, row).is_some() {
            return None;
        }
    }
    let mut out = BTreeMap::new();
    for &(id, i, vertex) in selected {
        let row = *refs.get(&id)?;
        let size = row.3.len();
        if row.4
            || size < 2
            || i >= size
            || (!vertex && i == size - 1)
            || (vertex && (i == 0 || i == size - 1))
        {
            return None;
        }
        let plan = out.entry(id).or_insert_with(|| Plan {
            row,
            movable: vec![false; size],
            edges: vec![false; size - 1],
        });
        plan.movable[i] = true;
        if !vertex {
            plan.edges[i] = true;
            plan.movable[i + 1] = true;
        }
    }
    for plan in out.values_mut() {
        plan.movable[0] = false;
        *plan.movable.last_mut()? = false;
    }
    for &(id, i) in locks {
        if let Some(plan) = out.get_mut(&id) {
            *plan.movable.get_mut(i)? = false;
        }
    }
    if selected.iter().any(|&(id, i, v)| v && !out[&id].movable[i]) {
        return None;
    }
    (!out.is_empty()).then_some(out)
}

fn join(path: &mut Path, b: Pt, elbow: Option<bool>) -> Option<()> {
    let a = *path.last()?;
    if !finite(b) || length(sub(a, b)) <= EPS {
        return None;
    }
    if let Some(alternate) = elbow {
        if !octilinear(sub(a, b)) {
            let middle = manual_path(a, b, alternate);
            if middle.len() != 3 {
                return None;
            }
            path.push(middle[1]);
        }
    }
    path.push(b);
    Some(())
}

impl Plan<'_> {
    /// Use the full 2D delta at every selected mobile handle. At a pinned
    /// boundary the end stays in place; the adjoining copper changes shape.
    fn propose(&self, delta: Pt, grid: f64, elbow: Option<(bool, bool)>) -> Option<Path> {
        let src = &self.row.3;
        let mut path = vec![src[0]];
        for (i, pair) in src.windows(2).enumerate() {
            let (a, b) = (pair[0], pair[1]);
            let (ma, mb) = (self.movable[i], self.movable[i + 1]);
            let target = if mb { rounded(add(b, delta), grid) } else { b };
            if ma || mb {
                let alt = elbow.map(|(incoming, outgoing)| if mb { incoming } else { outgoing });
                join(&mut path, target, alt)?;
            } else if self.edges[i] {
                // Both ends fixed. Create a movable span with shoulders,
                // even if the requested shift exceeds half the edge length.
                let d = sub(b, a);
                let l = length(d);
                if l <= EPS {
                    return None;
                }
                let u = mul(d, 1. / l);
                let n = (-u.1, u.0);
                let h = dot(n, delta);
                if h.abs() <= EPS {
                    return None;
                }
                let inset = if h.abs() < l * 0.5 - EPS {
                    h.abs()
                } else if elbow.is_some() {
                    0.
                } else {
                    l * 0.25
                };
                let shift = mul(n, h);
                let left = rounded(add(add(a, mul(u, inset)), shift), grid);
                let right = rounded(add(add(b, mul(u, -inset)), shift), grid);
                join(&mut path, left, elbow.map(|v| v.0))?;
                join(&mut path, right, elbow.map(|v| v.0))?;
                join(&mut path, b, elbow.map(|v| v.1))?;
            } else {
                // Existing unrestricted-angle segments outside the edit
                // must stay byte-for-byte identical even in 45° mode.
                path.push(b);
            }
        }
        if path == *src || !valid(&path) {
            return None;
        }
        Some(path)
    }
}

// A face is the edge of a reference stroke facing the cursor. Coordinates
// are longitudinal (start, end) and transverse (distance to the face).
struct Face {
    start: f64,
    end: f64,
    distance: f64,
    upper: bool,
}

/// Sweep the projected reference intervals. At each span use only the
/// closest copper on each side, so a distant pair cannot hide a nearer
/// trace. Sorting once avoids a quadratic comparison of all neighbours.
fn centered(
    mut faces: Vec<Face>,
    needed: f64,
    snap: f64,
    len: f64,
    fixed: bool,
    delta: Pt,
    normal: Pt,
) -> Option<(f64, f64, Pt)> {
    if !faces.iter().any(|f| f.upper) || !faces.iter().any(|f| !f.upper) {
        return None;
    }
    faces.sort_by(|a, b| a.distance.total_cmp(&b.distance));
    let mut events = Vec::with_capacity(faces.len() * 2);
    for (i, f) in faces.iter().enumerate() {
        events.push((f.start, i, true));
        events.push((f.end, i, false));
    }
    events.sort_by(|a, b| a.0.total_cmp(&b.0));
    let mut sides = [BTreeSet::new(), BTreeSet::new()];
    let mut best = None;
    for span in events.windows(2) {
        let (start, i, enter) = span[0];
        let side = &mut sides[faces[i].upper as usize];
        if enter {
            side.insert(i);
        } else {
            side.remove(&i);
        }
        let end = span[1].0;
        if end - start <= EPS {
            continue;
        }
        let (Some(&lo), Some(&hi)) = (sides[0].first(), sides[1].first()) else {
            continue;
        };
        let below = faces[lo].distance;
        let above = faces[hi].distance;
        // Equal gap to the two *edges*, including unlike reference widths.
        let offset = (above - below) * 0.5;
        if offset.abs() > snap || (above + below) * 0.5 < needed {
            continue;
        }
        let target = add(delta, mul(normal, offset));
        let h = dot(normal, target).abs();
        if length(target) <= EPS || (fixed && h <= EPS) {
            continue;
        }
        // With fixed ends the two access ramps are not parallel copper.
        let inset = if fixed && h < len * 0.5 - EPS { h } else { 0. };
        let overlap = end.min(len - inset) - start.max(inset);
        let key = (offset.abs(), -overlap, target);
        if overlap > EPS && best.is_none_or(|k| key < k) {
            best = Some(key);
        }
    }
    best
}

/// Find a common displacement for the entire selection. Match existing
/// parallel copper only where its projection overlaps the moved segment.
/// Rounding reserve is additive; snapping can never relax a spacing rule.
fn magnetic(
    plans: &BTreeMap<i64, Plan<'_>>,
    rows: &[Row],
    delta: Pt,
    clearance: f64,
    snap: f64,
    grid: f64,
) -> Option<(Pt, &'static str)> {
    let mut best = None;
    let mut center = None;
    let reserve = (grid * 2.).max(0.000_002);
    // Only the reference search is capped for large multi-selections.
    // The displacement and validation still cover every selected trace.
    let edges = plans.values().flat_map(|plan| {
        plan.edges
            .iter()
            .enumerate()
            .filter_map(move |(i, &chosen)| {
                (chosen && plan.movable[i] == plan.movable[i + 1]).then_some((plan, i))
            })
    });
    for (plan, i) in edges.take(24) {
        let row = plan.row;
        let a = row.3[i];
        let d = sub(row.3[i + 1], a);
        let l = length(d);
        if l <= EPS {
            continue;
        }
        let u = mul(d, 1. / l);
        let n = (-u.1, u.0);
        let origin = if plan.movable[i] {
            add(a, delta)
        } else {
            add(a, mul(n, dot(delta, n)))
        };
        let mut faces = Vec::new();
        for (id, _, width, path, _) in rows {
            if plans.contains_key(id) || !width.is_finite() || *width <= 0. {
                continue;
            }
            let pitch = 0.5 * (row.2 + width) + clearance + reserve;
            for s in path.windows(2) {
                let distance = dot(n, sub(s[0], origin));
                if !distance.is_finite() || distance * dot(n, sub(s[0], a)) <= 0. {
                    continue;
                }
                let v = sub(s[1], s[0]);
                if dot(n, v).abs() > EPS {
                    continue;
                }
                let x = dot(u, sub(s[0], origin));
                let y = x + dot(u, v);
                let start = 0f64.max(x.min(y));
                let end = l.min(x.max(y));
                let shared = end - start;
                if shared <= EPS {
                    continue;
                }
                faces.push(Face {
                    start,
                    end,
                    distance: distance.abs() - width * 0.5,
                    upper: distance > 0.,
                });
                let adjust = distance - pitch.copysign(distance);
                if adjust.abs() > snap {
                    continue;
                }
                let target = add(delta, mul(n, adjust));
                let key = (adjust.abs(), -shared, target);
                if length(target) > EPS && best.is_none_or(|k| key < k) {
                    best = Some(key);
                }
            }
        }
        if let Some(key) = centered(
            faces,
            row.2 * 0.5 + clearance + reserve,
            snap,
            l,
            !plan.movable[i],
            delta,
            n,
        ) {
            if center.is_none_or(|old| key < old) {
                center = Some(key);
            }
        }
    }
    center
        .map(|v| (v.2, "Centralizado entre duas trilhas paralelas"))
        .or_else(|| best.map(|v| (v.2, "Alinhado a uma trilha paralela")))
}

// Prefer fewer kinks and avoid acute inside angles. Rank complete batches
// consistently without comparing candidates that move different distances.
fn score(batch: &Batch) -> (usize, usize, f64) {
    let (mut acute, mut turns, mut total) = (0, 0, 0.);
    for (_, path) in batch {
        for corner in path.windows(3) {
            let u = sub(corner[1], corner[0]);
            let v = sub(corner[2], corner[1]);
            let norm = length(u) * length(v);
            if dot(u, v) < -EPS * norm {
                acute += 1;
            }
            if dot(u, v) < (1. - EPS) * norm {
                turns += 1;
            }
        }
        for pair in path.windows(2) {
            total += length(sub(pair[1], pair[0]));
        }
    }
    (acute, turns, total)
}

/// Return proposals in preference order. The smart mode keeps the exact
/// cursor displacement as fallback in case the magnet or elbows fail DRC.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn edit307_candidates(
    rows: Vec<Row>,
    selected: Vec<Selection>,
    locks: Vec<(i64, usize)>,
    delta: Pt,
    mode: &str,
    clearance: f64,
    snap: f64,
    grid: f64,
) -> Vec<(Batch, String)> {
    if !matches!(mode, "free" | "smart" | "45")
        || !finite(delta)
        || length(delta) <= EPS
        || [clearance, snap, grid]
            .iter()
            .any(|&x| !x.is_finite() || x < 0.)
    {
        return vec![];
    }
    let Some(plans) = plans(&rows, &selected, &locks) else {
        return vec![];
    };
    if plans
        .values()
        .any(|plan| !plan.row.2.is_finite() || plan.row.2 <= 0.)
    {
        return vec![];
    }
    let mut shifts = vec![];
    if mode == "smart" && snap > 0. {
        if let Some(proposal) = magnetic(&plans, &rows, delta, clearance, snap, grid) {
            shifts.push(proposal);
        }
    }
    shifts.push((delta, ""));
    let mut result: Vec<(Batch, String)> = vec![];
    for (d, label) in shifts {
        let mut ranked = vec![];
        for elbow in [
            Some((true, false)),
            Some((false, true)),
            Some((true, true)),
            Some((false, false)),
            None,
        ] {
            if (mode == "free" && elbow.is_some()) || (mode == "45" && elbow.is_none()) {
                continue;
            }
            let batch = plans
                .iter()
                .map(|(&id, p)| Some((id, p.propose(d, grid, elbow)?)))
                .collect::<Option<Batch>>();
            let Some(batch) = batch else {
                continue;
            };
            let (acute, turns, length) = score(&batch);
            ranked.push(((acute, elbow.is_none(), turns, length), batch));
        }
        ranked.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal));
        for (_, batch) in ranked {
            if !result.iter().any(|(seen, _)| *seen == batch) {
                result.push((batch, label.into()));
            }
        }
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;
    fn wire(id: i64, y: f64) -> Row {
        (id, id, 0.2, vec![(0., y), (2., y), (6., y), (8., y)], false)
    }
    #[test]
    fn rectangle_includes_width_and_round_caps_in_any_direction() {
        let row = wire(7, 0.);
        let rev = edit307_box(vec![row.clone()], (6.1, 0.1), (1.9, -0.1));
        assert_eq!(rev, vec![(7, 1)]);
        assert!(edit307_box(vec![row.clone()], (2., -0.1), (6., 0.1)).is_empty());
        assert!(edit307_box(vec![row], (-1., -0.1), (9., 0.09)).is_empty());
    }

    #[test]
    fn free_move_keeps_tangential_motion_and_exact_endpoints() {
        let row = wire(9, 0.);
        let replies = edit307_candidates(
            vec![row],
            vec![(9, 1, false)],
            vec![],
            (0.25, 0.75),
            "free",
            0.2,
            0.1,
            0.,
        );
        assert_eq!(
            replies,
            vec![(
                vec![(9, vec![(0., 0.), (2.25, 0.75), (6.25, 0.75), (8., 0.)])],
                String::new()
            )]
        );
    }

    #[test]
    fn adjacent_selection_moves_shared_vertex_once_and_keeps_pin() {
        let replies = edit307_candidates(
            vec![wire(1, 0.), wire(3, 1.)],
            vec![(1, 0, false), (1, 1, false), (3, 1, false)],
            vec![(3, 2)],
            (0.25, 0.5),
            "free",
            0.2,
            0.1,
            0.,
        );
        assert_eq!(replies.len(), 1);
        let b = &replies[0].0;
        assert_eq!(b.len(), 2);
        assert_eq!(b[0].1[1], (2.25, 0.5));
        assert_eq!(b[0].1[2], (6.25, 0.5));
        assert_eq!(b[1].1[1], (2.25, 1.5));
        assert_eq!(b[1].1[2], (6., 1.));
    }

    #[test]
    fn blocked_handle_or_locked_wire_cancels_whole_batch() {
        let mut locked = wire(7, 0.);
        locked.4 = true;
        assert!(edit307_candidates(
            vec![locked, wire(3, 1.)],
            vec![(3, 1, false), (7, 1, false)],
            vec![],
            (1., 1.),
            "free",
            0.2,
            0.,
            0.
        )
        .is_empty());
        for i in [0, 1, 3, usize::MAX] {
            assert!(edit307_candidates(
                vec![wire(9, 0.)],
                vec![(9, i, true)],
                vec![(9, 1)],
                (1., 1.),
                "free",
                0.2,
                0.,
                0.
            )
            .is_empty());
        }
    }

    #[test]
    fn angular_handle_routes_both_neighbors_and_preserves_pinned_point() {
        let replies = edit307_candidates(
            vec![wire(4, 0.)],
            vec![(4, 1, true)],
            vec![(4, 2)],
            (0.5, 0.75),
            "45",
            0.2,
            0.,
            0.,
        );
        assert!(!replies.is_empty());
        for (batch, _) in replies {
            let path = &batch[0].1;
            assert!(path.contains(&(2.5, 0.75)) && path.contains(&(6., 0.)));
            assert!(path.windows(2).all(|s| octilinear(sub(s[1], s[0]))));
        }
    }

    #[test]
    fn selected_span_with_both_ends_fixed_can_move_beyond_half_length() {
        let replies = edit307_candidates(
            vec![(2, 2, 0.2, vec![(0., 0.), (1., 0.)], false)],
            vec![(2, 0, false)],
            vec![],
            (0., 2.),
            "45",
            0.2,
            0.,
            0.,
        );
        let path = &replies[0].0[0].1;
        assert_eq!(*path, vec![(0., 0.), (0., 2.), (1., 2.), (1., 0.)]);
    }

    #[test]
    fn magnet_respects_both_widths_clearance_and_keeps_raw_fallback() {
        let mut ref_wire = wire(8, 1.);
        ref_wire.2 = 0.4;
        ref_wire.4 = true;
        let replies = edit307_candidates(
            vec![ref_wire, wire(4, 0.)],
            vec![(4, 1, false)],
            vec![],
            (0., 0.52),
            "smart",
            0.2,
            0.05,
            0.001,
        );
        let (first, label) = &replies[0];
        assert!(!label.is_empty());
        let path = &first[0].1;
        assert!(path.iter().all(|p| 1. - p.1 >= 0.2 + 0.1 + 0.2));
        assert!(path.contains(&(2., 0.498)));
        assert!(replies
            .iter()
            .any(|(b, msg)| msg.is_empty() && b[0].1.contains(&(2., 0.52))));
    }

    #[test]
    fn center_uses_facing_copper_edges_and_prefers_equal_gaps() {
        let mut top = wire(9, 0.6);
        top.2 = 0.4;
        top.3.reverse();
        top.4 = true;
        let replies = edit307_candidates(
            vec![wire(3, -0.4), top, wire(4, 0.1)],
            vec![(4, 1, false)],
            vec![],
            (0., -0.005),
            "smart",
            0.2,
            0.05,
            0.001,
        );
        // Edges at -0.3 and +0.4. The equal-gap centre is +0.05 even
        // though the single-neighbour magnet nearby is at +0.098.
        let (first, label) = &replies[0];
        assert!(label.starts_with("Centralizado"));
        let path = &first[0].1;
        assert!(path.contains(&(2., 0.05)) && path.contains(&(6., 0.05)));
        assert!(replies
            .iter()
            .any(|(b, msg)| msg.is_empty() && b[0].1.iter().any(|p| (p.1 - 0.095).abs() < EPS)));
    }

    #[test]
    fn no_center_if_projections_do_not_share_a_span_or_channel_is_too_narrow() {
        let test = |upper: Row, lower: Row| {
            let replies = edit307_candidates(
                vec![wire(4, 0.), upper, lower],
                vec![(4, 1, false)],
                vec![],
                (0., 0.01),
                "smart",
                0.2,
                0.05,
                0.001,
            );
            assert!(!replies.is_empty());
            assert!(replies
                .iter()
                .all(|(_, msg)| !msg.starts_with("Centralizado")));
        };
        test(
            (1, 1, 0.2, vec![(2., 1.), (4., 1.)], false),
            (2, 2, 0.2, vec![(6., -1.), (4., -1.)], false),
        );
        test(wire(1, 0.38), wire(2, -0.38));
        test(wire(1, 1.4), wire(2, -1.));
    }

    #[test]
    fn insert_projects_and_removal_does_not_move_ends() {
        let path = vec![(0., 0.), (3., 0.)];
        let split = edit307_insert(path.clone(), 0, (1.31, 0.29), 0.1);
        assert_eq!(split[1], (1.3, 0.));
        assert_eq!(edit307_remove(split, 1, "45"), path);
        assert!(edit307_insert(path.clone(), 0, (0., 1.), 0.1).is_empty());
        assert!(edit307_remove(path, 0, "free").is_empty());
    }

    #[test]
    fn via_axis_snap_has_limited_radius_and_avoids_coincidence() {
        let p = (1.02, 2.03);
        let anchors = vec![(1., 7.), (5., 2.)];
        assert_eq!(edit307_snap(p, anchors.clone(), 0.05), ((1., 2.), true));
        assert_eq!(edit307_snap(p, anchors, 0.01), (p, false));
        assert_eq!(
            edit307_snap(p, vec![(1., 200.), (1., 2.)], 0.05),
            (p, false)
        );
    }
}
