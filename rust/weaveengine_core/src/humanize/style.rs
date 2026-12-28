//! Geometric candidates for the final drawing. All candidates still need
//! the ordered gate, local copper and complete board checks.
use super::*;

/// Keep the end points and the large deviations of a sampled elastic run.
/// Iterative Ramer–Douglas–Peucker, bounded even on an alternating staircase.
fn spine(path: &[Point], tolerance: f64) -> Option<Vec<Point>> {
    let end = path.len() - 1;
    let mut stack = vec![(0, end)];
    let mut indices = vec![0, end];
    while let Some((i, j)) = stack.pop() {
        if indices.len() > 32 {
            return None;
        }
        let mut best = tolerance;
        let mut peak = i;
        for k in i + 1..j {
            let d = distance_segment(path[k], path[i], path[j]);
            if d > best {
                peak = k;
                best = d;
            }
        }
        if peak != i {
            indices.push(peak);
            stack.extend([(i, peak), (peak, j)]);
        }
    }
    indices.sort_unstable();
    Some(indices.into_iter().map(|i| path[i]).collect())
}

/// Intersect adjacent support lines instead of rounding each vertex
/// separately. The first and last lines go through the fixed terminals.
fn align(path: &[Point], limit: f64) -> Option<Vec<Point>> {
    let end = path.len() - 1;
    let mut lines = Vec::new();
    for (i, pair) in path.windows(2).enumerate() {
        let delta = sub(pair[1], pair[0]);
        let axis = nearest_axis(delta);
        let dir = if cross(delta, axis).abs() <= limit {
            axis
        } else {
            unit(delta)
        };
        let origin = if i == 0 {
            pair[0]
        } else if i + 1 == end {
            pair[1]
        } else {
            mul(add(pair[0], pair[1]), 0.5)
        };
        lines.push((origin, dir));
    }
    let mut out = vec![path[0]];
    for (i, pair) in lines.windows(2).enumerate() {
        let ((a, u), (b, v)) = (pair[0], pair[1]);
        let det = cross(u, v);
        if det.abs() < 0.1 {
            return None;
        }
        let intersection = add(a, mul(u, cross(sub(b, a), v) / det));
        if dist(intersection, path[i + 1]) > limit {
            return None;
        }
        out.push(intersection);
    }
    out.push(path[end]);
    out.windows(2)
        .zip(lines)
        .all(|(p, (_, axis))| dot(sub(p[1], p[0]), axis) > EPS)
        .then_some(out)
}

/// Independent fillets trim at most a quarter of either adjacent leg, so
/// there is always a straight length between two successive turns.
fn fillets(path: &[Point], arc: bool) -> Vec<Point> {
    if !arc {
        return path.to_vec();
    }
    let mut out = vec![path[0]];
    for p in path.windows(3) {
        let u = unit(sub(p[1], p[0]));
        let v = unit(sub(p[2], p[1]));
        if dot(u, v) < 0. || cross(u, v).abs() < 0.05 {
            out.push(p[1]);
        } else {
            let rounded = arc_corner(p[0], p[1], p[2]);
            out.extend_from_slice(&rounded[1..rounded.len() - 1]);
        }
    }
    out.push(*path.last().unwrap());
    out
}

/// Slide a diagonal between parallel approaches. Include asymmetric leads
/// to clear obstacles at one end while keeping the opposite pad centred.
fn diagonal(a: Point, b: Point, arc: bool, choices: &mut Vec<Vec<Point>>) {
    let v = sub(b, a);
    for axis in [(v.0.signum(), 0.), (0., v.1.signum()), nearest_axis(v)] {
        let step = cross(axis, v).abs();
        let room = dot(axis, v) - step;
        if step <= EPS || room <= EPS {
            continue;
        }
        for balance in [0.5, 0.25, 0.75] {
            let left = add(a, mul(axis, room * balance));
            let right = sub(b, mul(axis, room * (1. - balance)));
            choices.push(fillets(&[a, left, right, b], arc));
        }
    }
}

/// Fast whole-wire pass. All alternatives keep both terminals fixed.
pub(super) fn trunks(t: &TraceInput, arc: bool) -> Vec<Vec<Point>> {
    let path = &t.6;
    let old = angles(path);
    if old.0 == 0 {
        return vec![];
    }
    let (a, b) = (path[0], *path.last().unwrap());
    let mut choices = corners(a, b, arc);
    if old.0 >= 2 {
        diagonal(a, b, arc, &mut choices);
    }
    let allowance = t.3.max(0.01);
    for scale in [1.5, 0.7, 0.3, 0.12, 0.05] {
        let Some(s) = spine(path, scale * allowance) else {
            continue;
        };
        if s.len() < 3 || s.len() > old.0 + 2 {
            continue;
        }
        if let Some(aligned) = align(&s, scale * allowance) {
            choices.push(fillets(&aligned, arc));
        }
        if arc && s.len() < path.len() {
            choices.push(fillets(&s, true));
        }
    }
    let score = bend_cost(path, arc, old);
    let outside = off_axis_trunks(path);
    let mut ranked = Vec::new();
    for p in choices {
        let new = angles(&p);
        if new.0 > old.0
            || new.1 > old.1
            || !keeps_pad_entries(t, path, &p)
            || off_axis_trunks(&p) > outside + EPS
            || length(&p) > length(path) + allowance
            || (!arc && p.windows(2).any(|w| !octilinear(sub(w[1], w[0]))))
        {
            continue;
        }
        let trial = bend_cost(&p, arc, new);
        if trial + 1e-5 < score {
            ranked.push((new.1, new.0, trial, p));
        }
    }
    ranked.sort_by(|a, b| (a.0, a.1).cmp(&(b.0, b.1)).then(a.2.total_cmp(&b.2)));
    ranked.dedup();
    ranked.into_iter().map(|(_, _, _, p)| p).collect()
}

/// Project the incoming segment onto the actual pad axis, then fit a
/// single bend onto a longer downstream run. Avoid an extra bend just
/// outside the pad caused by a fixed-length exit.
pub(super) fn lead(
    path: &[Point],
    centre: Point,
    axis: Point,
    extent: f64,
    arc: bool,
) -> Vec<Vec<Point>> {
    let mut choices = Vec::new();
    let mut used = 0;
    for (i, &anchor) in path.iter().enumerate().skip(1) {
        let delta = sub(anchor, centre);
        let x = dot(axis, delta);
        if x.abs() < extent + 0.2 || (i + 1 < path.len() && dist(anchor, path[i + 1]) < 0.1) {
            continue;
        }
        used += 1;
        if used > 5 && i + 1 < path.len() {
            continue;
        }
        let dir = mul(axis, x.signum());
        let across = cross(dir, delta).abs();
        let mut leads = vec![x.abs() - across, x.abs()];
        if let Some(&next) = path.get(i + 1) {
            let tail = unit(sub(next, anchor));
            let det = cross(dir, tail);
            if det.abs() > EPS && cross(dir, delta) / det > EPS {
                leads.push(cross(delta, tail) / det);
            }
        }
        for d in leads {
            if d < extent + 0.2 || d > x.abs() + EPS {
                continue;
            }
            let point = add(centre, mul(dir, d));
            let mut trial = if close(point, anchor) {
                vec![centre, anchor]
            } else {
                fillets(&[centre, point, anchor], arc)
            };
            if dist(trial[1], centre) + EPS < extent + 0.2 {
                continue;
            }
            trial.extend_from_slice(&path[i + 1..]);
            choices.push(trial);
        }
    }
    choices
}

pub(super) fn paired_leads(t: &TraceInput, arc: bool) -> Vec<Vec<Point>> {
    let mut paths = Vec::new();
    if let (Some((a, _)), Some((b, _))) = &t.7 {
        diagonal(*a, *b, arc, &mut paths);
        paths.extend(corners(*a, *b, arc));
    }
    paths
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn displaced_vertices_share_a_single_axis() {
        let s = [(0., 0.), (3., 0.06), (5.05, 1.98), (10., 2.)];
        let p = align(&s, 0.15).unwrap();
        assert!(p.windows(2).all(|w| octilinear(sub(w[1], w[0]))));
        assert_eq!((p[0], p[3]), (s[0], s[3]));
    }
    #[test]
    fn diagonal_has_two_turns_and_keeps_straight_leads() {
        let mut paths = vec![];
        diagonal((0., 0.), (10., 2.), true, &mut paths);
        let p = &paths[0];
        assert_eq!(angles(p).0, 2);
        assert!(p[1].0 >= 3.4 && p[1].1.abs() < EPS);
        assert!((p[p.len() - 2].1 - 2.).abs() < EPS);
    }
    #[test]
    fn entry_follows_axis_until_the_diagonal_can_reach_the_next_point() {
        let p = [(1., 1.), (1.2, 1.1), (1.4, 1.25), (6., 3.)];
        let paths = lead(&p, p[0], (1., 0.), 0.9, false);
        assert!(paths.contains(&vec![p[0], (4., 1.), p[3]]));
    }
}
