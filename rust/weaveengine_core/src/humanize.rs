//! Final copper proposals. The router's state and the original gate map are read-only.
use numpy::{PyReadonlyArray3, PyUntypedArrayMethods};
use pyo3::prelude::*;
use std::collections::{HashMap, HashSet};
use std::time::Instant;
mod constrained;
mod collective;
mod corridors;
pub(crate) mod energy;
mod organizer;
mod refine;
mod roads;
mod style;
mod vias;
use corridors::Corridors;

type Point = (f64, f64);
type Pad = (Point, Vec<Point>);
type TraceInput = (
    i64,
    usize,
    i64,
    f64,
    bool,
    bool,
    Vec<Point>,
    (Option<Pad>, Option<Pad>),
    Option<(i64, i64)>,
);
type Via = (i64, i64, Point, f64, bool);
type TraceEdit = (i64, Vec<Point>);
type ViaEdit = (i64, Option<Point>);
type WidthEdit = (i64, f64);
type Phase = (usize, usize, usize, f64);
type FixedCopper = (Vec<usize>, [f64; 4]);
type CorridorChange = (i64, Vec<usize>, usize, usize, f64, f64);
#[derive(IntoPyObject)]
pub(super) struct Metrics(
    usize,
    f64,
    usize,
    f64,
    usize,
    Option<f64>,
    usize,
    usize,
    f64,
    usize,
    Option<f64>,
    f64,
    f64,
);
const EPS: f64 = 1e-8;
const CELL: f64 = 2.0;
const VIA_PHASE: usize = 4;

fn add(a: Point, b: Point) -> Point {
    (a.0 + b.0, a.1 + b.1)
}
fn sub(a: Point, b: Point) -> Point {
    (a.0 - b.0, a.1 - b.1)
}
fn mul(a: Point, n: f64) -> Point {
    (a.0 * n, a.1 * n)
}
fn norm(a: Point) -> f64 {
    a.0.hypot(a.1)
}
fn dot(a: Point, b: Point) -> f64 {
    a.0 * b.0 + a.1 * b.1
}
fn cross(a: Point, b: Point) -> f64 {
    a.0 * b.1 - a.1 * b.0
}
fn normal(a: Point) -> Point {
    (-a.1, a.0)
}
fn unit(a: Point) -> Point {
    mul(a, norm(a).max(EPS).recip())
}
fn dist(a: Point, b: Point) -> f64 {
    norm(sub(a, b))
}
fn close(a: Point, b: Point) -> bool {
    dist(a, b) <= EPS
}
fn length(points: &[Point]) -> f64 {
    points.windows(2).map(|p| dist(p[0], p[1])).sum()
}
fn distance_segment(p: Point, a: Point, b: Point) -> f64 {
    let d = sub(b, a);
    dist(
        p,
        add(
            a,
            mul(d, (dot(sub(p, a), d) / dot(d, d).max(EPS)).clamp(0., 1.)),
        ),
    )
}

fn cells(a: Point, b: Point) -> impl Iterator<Item = (i32, i32)> {
    let start = |a: f64, b: f64| (a.min(b) / CELL).floor() as i32;
    let stop = |a: f64, b: f64| (a.max(b) / CELL).floor() as i32;
    (start(a.0, b.0)..=stop(a.0, b.0))
        .flat_map(move |x| (start(a.1, b.1)..=stop(a.1, b.1)).map(move |y| (x, y)))
}

#[derive(Default)]
struct Gates {
    edges: Vec<(Point, Point)>,
    grid: HashMap<(i32, i32), Vec<usize>>,
}

impl Gates {
    fn push(&mut self, a: Point, b: Point) {
        let slot = self.edges.len();
        self.edges.push((a, b));
        if close(a, b) {
            return;
        }
        for cell in cells(a, b) {
            self.grid.entry(cell).or_default().push(slot);
        }
    }

    fn crossings(&self, points: &[Point], quantum: f64) -> Vec<(usize, bool)> {
        let quantize = |p: Point| {
            (
                (p.0 / quantum).round_ties_even() * quantum,
                (p.1 / quantum).round_ties_even() * quantum,
            )
        };
        let mut result = Vec::new();
        let mut seen = HashSet::new();
        let mut hits = Vec::new();
        for (i, p) in points.windows(2).enumerate() {
            let (a, b) = (quantize(p[0]), quantize(p[1]));
            let v = sub(b, a);
            seen.clear();
            hits.clear();
            for cell in cells(a, b) {
                for &edge in self.grid.get(&cell).into_iter().flatten() {
                    if !seen.insert(edge) {
                        continue;
                    }
                    let (c, d) = self.edges[edge];
                    let w = sub(d, c);
                    let denominator = cross(v, w);
                    if denominator.abs() < EPS {
                        continue;
                    }
                    let delta = sub(c, a);
                    let t = cross(delta, w) / denominator;
                    let u = cross(delta, v) / denominator;
                    if !(-EPS..1. - EPS).contains(&t) || !(-EPS..=1. + EPS).contains(&u) {
                        continue;
                    }
                    if t.abs() < EPS {
                        // A tangent at a polyline vertex does not cross the gate.
                        if i == 0 {
                            continue;
                        }
                        let prior = cross(w, sub(quantize(points[i - 1]), c));
                        let next = cross(w, sub(b, c));
                        if prior * next >= 0. {
                            continue;
                        }
                    }
                    hits.push(((t * 1e8).round() as i64, edge, denominator > 0.));
                }
            }
            hits.sort_unstable();
            result.extend(hits.iter().map(|&(_, edge, sign)| (edge, sign)));
        }
        result
    }
}

fn octilinear(v: Point) -> bool {
    let (x, y) = (v.0.abs(), v.1.abs());
    x.min(y) <= 1e-6 || (x - y).abs() <= 1e-6
}

fn angles(points: &[Point]) -> (usize, usize, f64) {
    let mut bends = 0;
    let mut acute = 0;
    let mut square = 0.;
    for p in points.windows(2) {
        let v = sub(p[1], p[0]);
        // Count length within one degree of the four preferred directions.
        let angle = v.1.atan2(v.0);
        let step = std::f64::consts::FRAC_PI_4;
        if (angle - (angle / step).round() * step).abs() <= 1f64.to_radians() {
            square += norm(v);
        }
    }
    let mut turns = Vec::new();
    for p in points.windows(3) {
        let (a, b) = (sub(p[1], p[0]), sub(p[2], p[1]));
        if norm(a).min(norm(b)) <= EPS {
            continue;
        }
        let angle = cross(a, b).atan2(dot(a, b));
        let curvature = 2. * cross(a, b) / (norm(a) * norm(b) * norm(add(a, b))).max(EPS);
        turns.push((angle, curvature));
        acute += usize::from(angle.abs() > std::f64::consts::FRAC_PI_2 + 1e-6);
    }
    let comparable = |a: (f64, f64), b: (f64, f64)| {
        a.0.signum() == b.0.signum() && a.0.abs().min(b.0.abs()) > 1f64.to_radians()
    };
    let same_arc = |a: (f64, f64), b: (f64, f64)| {
        comparable(a, b) && (a.1 - b.1).abs() <= 0.12 * a.1.abs().max(b.1.abs())
    };
    let tangent = |join: (f64, f64), arc: (f64, f64)| {
        comparable(join, arc) && join.0.abs() <= 0.65 * arc.0.abs() && join.1.abs() < arc.1.abs()
    };
    for (i, &turn) in turns.iter().enumerate() {
        if turn.0.abs() <= 1f64.to_radians() {
            continue;
        }
        let joined = i > 0 && {
            let prior = turns[i - 1];
            same_arc(prior, turn)
                || (turns.get(i + 1).is_some_and(|&next| same_arc(turn, next))
                    && tangent(prior, turn))
                || (i > 1 && same_arc(turns[i - 2], prior) && tangent(turn, prior))
        };
        bends += usize::from(!joined);
    }
    (bends, acute, square)
}

fn arc_corner(a: Point, c: Point, b: Point) -> Vec<Point> {
    let (left, right) = (unit(sub(a, c)), unit(sub(b, c)));
    let half = cross(left, right).abs().atan2(dot(left, right)) / 2.;
    let trim = (dist(c, a).min(dist(c, b)) * 0.25).min(0.5);
    let centre = add(c, mul(unit(add(left, right)), trim / half.cos()));
    let radius = trim * half.tan();
    let start = sub(add(c, mul(left, trim)), centre);
    let end = sub(add(c, mul(right, trim)), centre);
    let sweep = cross(start, end).atan2(dot(start, end));
    let start_angle = start.1.atan2(start.0);
    let mut result = vec![a];
    for i in 0..=8 {
        let angle = start_angle + sweep * i as f64 / 8.;
        let (sin, cos) = angle.sin_cos();
        result.push(add(centre, (radius * cos, radius * sin)));
    }
    result.push(b);
    result
}

fn corners(a: Point, b: Point, arc: bool) -> Vec<Vec<Point>> {
    let (x, y) = sub(b, a);
    if octilinear((x, y)) {
        return vec![vec![a, b]];
    }
    let mut paths = Vec::new();
    let d = x.abs().min(y.abs());
    let step = (d.copysign(x), d.copysign(y));
    for c in [add(a, step), sub(b, step), (a.0, b.1), (b.0, a.1)] {
        if arc {
            paths.push(arc_corner(a, c, b));
        } else {
            paths.push(vec![a, c, b]);
        }
    }
    paths
}

// Length of straight runs outside the four preferred axes. Circular fillets
// arrive as chords. On a single circle, consecutive chord triples have the
// same signed curvature even if the sampling interval changes.
fn off_axis_trunks(points: &[Point]) -> f64 {
    let lengths: Vec<_> = points
        .windows(2)
        .map(|p| {
            let v = sub(p[1], p[0]);
            let angle = v.1.atan2(v.0);
            let step = std::f64::consts::FRAC_PI_4;
            if (angle - (angle / step).round() * step).abs() <= 1f64.to_radians() {
                0.
            } else {
                norm(v)
            }
        })
        .collect();
    let mut outside = lengths.iter().sum::<f64>();
    if outside <= EPS {
        return 0.;
    }
    let mut used = 0;
    let mut previous: Option<f64> = None;
    for (i, p) in points.windows(3).enumerate() {
        let (a, b) = (sub(p[1], p[0]), sub(p[2], p[1]));
        let turn = cross(a, b).atan2(dot(a, b)).abs();
        if !(1f64.to_radians()..=std::f64::consts::FRAC_PI_8).contains(&turn) {
            previous = None;
            continue;
        }
        let k = 2. * cross(a, b) / (norm(a) * norm(b) * norm(add(a, b))).max(EPS);
        if let Some(prior) = previous {
            if (prior - k).abs() <= 0.12 * k.abs().max(prior.abs()) {
                // The two turns span three circular chords. Count each once.
                outside -= lengths[used.max(i - 1)..i + 2].iter().sum::<f64>();
                used = i + 2;
            }
        }
        previous = Some(k);
    }
    outside.max(0.)
}

fn bend_score(points: &[Point], arc: bool) -> f64 {
    bend_cost(points, arc, angles(points))
}

fn bend_cost(points: &[Point], arc: bool, (bends, acute, square): (usize, usize, f64)) -> f64 {
    let len = length(points);
    let turns = if arc {
        // A sequence of arc samples has the turning cost of the arc itself.
        points
            .windows(3)
            .map(|p| {
                let (a, b) = (sub(p[1], p[0]), sub(p[2], p[1]));
                cross(a, b).abs().atan2(dot(a, b)) / std::f64::consts::FRAC_PI_4
            })
            .sum()
    } else {
        bends as f64
    };
    1000. * acute as f64
        + 0.8 * turns
        + 0.8 * bends as f64
        + len
        + 0.9
            * if arc {
                off_axis_trunks(points)
            } else {
                len - square
            }
}

fn pad_entry(path: &[Point], pad: &Pad, reverse: bool, arc: bool) -> Vec<Vec<Point>> {
    let (centre, outline) = pad;
    let mut path = path.to_vec();
    if reverse {
        path.reverse();
    }
    let Some((_, side)) = outline
        .windows(2)
        .map(|p| (dist(p[0], p[1]), unit(sub(p[1], p[0]))))
        .max_by(|a, b| a.0.total_cmp(&b.0))
    else {
        return Vec::new();
    };
    let mut result = Vec::new();
    for axis in [side, normal(side)] {
        let extent = outline
            .iter()
            .map(|&p| dot(axis, sub(p, *centre)).abs())
            .fold(0., f64::max);
        for mut proposal in style::lead(&path, *centre, axis, extent, arc) {
            if reverse {
                proposal.reverse();
            }
            result.push(proposal);
        }
        for (take, &anchor) in path
            .iter()
            .enumerate()
            .skip(1)
            .filter(|(_, p)| dist(**p, *centre) >= (extent + 0.2).max(0.65))
            .take(2)
        {
            let sign = dot(axis, sub(anchor, *centre)).signum();
            let lead = add(*centre, mul(axis, sign * (extent + 0.2)));
            for middle in corners(lead, anchor, arc) {
                let mut proposal = vec![*centre];
                proposal.extend(middle);
                proposal.extend_from_slice(&path[take + 1..]);
                if reverse {
                    proposal.reverse();
                }
                if angles(&proposal).1 <= angles(&path).1 {
                    result.push(proposal);
                }
            }
        }
    }
    result
}

fn off_axis(points: &[Point], pad: &Pad, reverse: bool) -> bool {
    let a = if reverse {
        points[points.len() - 1]
    } else {
        points[0]
    };
    let b = if reverse {
        points[points.len() - 2]
    } else {
        points[1]
    };
    if !close(a, pad.0) {
        return true;
    }
    let v = unit(sub(b, a));
    !pad.1
        .windows(2)
        .any(|p| cross(v, unit(sub(p[1], p[0]))).abs() <= 1f64.to_radians().sin())
}

fn off_axis_entries(trace: &TraceInput, points: &[Point]) -> usize {
    [(false, &trace.7 .0), (true, &trace.7 .1)]
        .into_iter()
        .filter(|(reverse, pad)| {
            pad.as_ref()
                .is_some_and(|pad| off_axis(points, pad, *reverse))
        })
        .count()
}

fn pad_entries(trace: &TraceInput, arc: bool) -> Vec<Vec<Point>> {
    let path = &trace.6;
    let before = off_axis_entries(trace, path);
    if before == 0 {
        return Vec::new();
    }
    let mut choices = style::paired_leads(trace, arc);
    for (reverse, end) in [(false, &trace.7 .0), (true, &trace.7 .1)] {
        let Some(pad) = end else { continue };
        if off_axis(path, pad, reverse) {
            // A wire is submitted once per phase. Include drawings that fix
            // both terminals while the first centred approach is still legal.
            if reverse {
                for first in choices.clone().iter().take(4) {
                    choices.extend(
                        pad_entry(first, pad, true, arc)
                            .into_iter()
                            .filter(|both| keeps_pad_entries(trace, first, both)),
                    );
                }
            }
            choices.extend(pad_entry(path, pad, reverse, arc));
        }
    }
    let primary_misses = |points: &[Point]| {
        [(false, &trace.7 .0), (true, &trace.7 .1)]
            .into_iter()
            .filter(|(reverse, end)| {
                let Some(pad) = end else { return false };
                let mut sides: Vec<_> = pad
                    .1
                    .windows(2)
                    .map(|p| sub(p[1], p[0]))
                    .filter(|s| norm(*s) > EPS)
                    .collect();
                sides.sort_by(|a, b| norm(*b).total_cmp(&norm(*a)));
                let Some(axis) = sides.first() else {
                    return false;
                };
                if norm(*axis) < norm(*sides.last().unwrap()) * 1.15 {
                    return false;
                }
                let n = points.len();
                let lead = if *reverse {
                    sub(points[n - 2], points[n - 1])
                } else {
                    sub(points[1], points[0])
                };
                cross(unit(lead), unit(*axis)).abs() > 1f64.to_radians().sin()
            })
            .count()
    };
    let (old_bends, old_acute, _) = angles(path);
    let limit = length(path) + (2. * trace.3).max(length(path) * 0.10);
    choices.retain(|p| {
        let misses = off_axis_entries(trace, p);
        let (bends, acute, _) = angles(p);
        misses < before
            && acute <= old_acute
            && keeps_pad_entries(trace, path, p)
            && bends <= old_bends + (before - misses)
            && length(p) <= limit
    });
    let mut ranked: Vec<_> = choices
        .into_iter()
        .map(|p| {
            (
                off_axis_entries(trace, &p),
                primary_misses(&p),
                bend_score(&p, arc) + 1.5 * angles(&p).0 as f64,
                p,
            )
        })
        .collect();
    ranked.sort_by(|a, b| {
        (a.0, a.1)
            .cmp(&(b.0, b.1))
            .then_with(|| a.2.total_cmp(&b.2))
    });
    ranked.dedup();
    ranked.into_iter().map(|(_, _, _, p)| p).collect()
}

fn keeps_pad_entries(t: &TraceInput, old: &[Point], new: &[Point]) -> bool {
    let tangent = |path: &[Point], reverse| {
        if reverse {
            sub(path[path.len() - 2], path[path.len() - 1])
        } else {
            sub(path[1], path[0])
        }
    };
    [(false, &t.7 .0), (true, &t.7 .1)]
        .into_iter()
        .all(|(reverse, pad)| {
            let Some(pad) = pad else { return true };
            if off_axis(old, pad, reverse) {
                return true;
            }
            let prior = tangent(old, reverse);
            let next = tangent(new, reverse);
            let axis = unit(prior);
            let lead = pad
                .1
                .iter()
                .map(|&p| dot(axis, sub(p, pad.0)))
                .fold(0., f64::max)
                + 0.2;
            !off_axis(new, pad, reverse)
                && dot(axis, unit(next)) >= 1f64.to_radians().cos()
                && norm(next) + EPS >= lead.min(norm(prior))
        })
}

type GridPoint = (i64, i64);
// Bound work per wire; a successful pass earns another small batch of checks.
const GATE_TRIALS_PER_WIRE: usize = 384;
const COPPER_TRIALS_PER_WIRE: usize = 128;
const COPPER_TRIALS_PER_PASS: usize = 32;

fn grid_points(path: &[Point], quantum: f64) -> Vec<GridPoint> {
    let mut out: Vec<_> = path
        .iter()
        .map(|&(x, y)| {
            (
                (x / quantum).round_ties_even() as i64,
                (y / quantum).round_ties_even() as i64,
            )
        })
        .collect();
    out.dedup();
    out
}

// Store the changed section with one anchor at either end. A simplification
// elsewhere on this wire must not resubmit the same local detour to the DRC.
fn shortcut_key(original: &[GridPoint], trial: &[GridPoint]) -> (Vec<GridPoint>, Vec<GridPoint>) {
    let prefix = original
        .iter()
        .zip(trial)
        .take_while(|(a, b)| a == b)
        .count();
    let last = original[prefix..]
        .iter()
        .rev()
        .zip(trial[prefix..].iter().rev())
        .take_while(|(a, b)| a == b)
        .count()
        .saturating_sub(1);
    let first = prefix.saturating_sub(1);
    (
        original[first..original.len() - last].to_vec(),
        trial[first..trial.len() - last].to_vec(),
    )
}

fn nearest_axis(v: Point) -> Point {
    let step = std::f64::consts::FRAC_PI_4;
    let (sin, cos) = ((v.1.atan2(v.0) / step).round() * step).sin_cos();
    (cos, sin)
}

// One bend cannot join two offset, parallel pad approaches. Replace a
// staircase with two 45-degree turns, sliding both turns together so that
// the original gate corridor and the centre of the span each get a trial.
fn parallel_shortcuts(path: &[Point], limit: f64, arc: bool, choices: &mut Vec<Vec<Point>>) {
    if path.len() < 5 {
        return;
    }
    let last = path.len() - 1;
    let (a, b) = (path[0], path[last]);
    let (first, end) = (sub(path[1], a), sub(b, path[last - 1]));
    let (first_len, end_len) = (norm(first), norm(end));
    if first_len.min(end_len) <= EPS {
        return;
    }
    // Elastic runs often have a slight skew. Snap to a common axis only if
    // both headings agree with it and each other within a third of 45°.
    let axis = nearest_axis(first);
    let (u, v) = (mul(first, first_len.recip()), mul(end, end_len.recip()));
    if dot(u, axis).min(dot(v, axis)).min(dot(u, v)) < 15f64.to_radians().cos() {
        return;
    }
    let delta = sub(b, a);
    let offset = cross(axis, delta).abs();
    let slack = dot(axis, delta) - offset;
    if offset <= EPS || slack <= EPS {
        return;
    }
    // Preserve the midpoint between the original first and last bends where
    // possible. Each fillet consumes at most a quarter of the common diagonal.
    let centre = slack * 0.5;
    let shift = (dot(first, axis) - dot(end, axis)) * 0.5;
    for lead in [centre, centre + shift]
        .into_iter()
        .take(if shift.abs() > EPS { 2 } else { 1 })
    {
        if lead <= EPS || lead >= slack - EPS {
            continue;
        }
        let p = add(a, mul(axis, lead));
        let q = sub(b, mul(axis, slack - lead));
        let trial = if arc {
            let mut left = arc_corner(a, p, q);
            left.pop();
            left.extend_from_slice(&arc_corner(p, q, b)[1..]);
            left
        } else {
            vec![a, p, q, b]
        };
        if length(&trial) <= limit + EPS {
            choices.push(trial);
        }
    }
}

// Sampling a fillet creates many short chords. Pair the longest legs rather
// than limiting the number of chords that separate the two anchors.
fn tangent_windows(lengths: &[f64]) -> Vec<(usize, usize)> {
    const RUNS: usize = 10;
    let mut legs = Vec::with_capacity(RUNS + 1);
    let span = |i: usize| lengths[i + 1] - lengths[i];
    for i in 0..lengths.len() - 1 {
        let pos = legs.partition_point(|&j| span(j) >= span(i));
        if pos < RUNS {
            legs.insert(pos, i);
            legs.truncate(RUNS);
        }
    }
    legs.sort_unstable();
    // If only the outer approaches are long, intermediate chords can still
    // fill all the other slots. Keep the full span available in that case.
    let mut windows = vec![(0, lengths.len() - 1)];
    for (k, &a) in legs.iter().enumerate() {
        for &b in legs[k + 1..].iter().take(3) {
            // Try the span with and without the straight approaches.
            if b >= a + 2 {
                windows.push((a, b + 1));
            }
            if b >= a + 4 {
                windows.push((a + 1, b));
            }
        }
    }
    windows.sort_unstable();
    windows.dedup();
    windows
}

// Keep one or both approach angles. Intersect their rays to replace the
// whole intervening bend sequence with one tangent circular fillet.
fn tangent_shortcuts(path: &[Point], limit: f64, choices: &mut Vec<Vec<Point>>) {
    let last = path.len() - 1;
    let (a, b) = (path[0], path[last]);
    let (u, v) = (unit(sub(path[1], a)), unit(sub(b, path[last - 1])));
    let left = nearest_axis(u);
    let right = nearest_axis(v);
    for (u, v) in [(left, v), (u, right), (u, v)] {
        let det = cross(u, v);
        if det.abs() < 1f64.to_radians().sin() || dot(u, v) < 0. {
            continue;
        }
        let (s, t) = (cross(sub(b, a), v) / det, cross(u, sub(b, a)) / det);
        if s.min(t) <= EPS {
            continue;
        }
        let trial = arc_corner(a, add(a, mul(u, s)), b);
        if length(&trial) <= limit + EPS && !choices.contains(&trial) {
            choices.push(trial);
        }
    }
}

fn simplifications<'a>(
    t: &TraceInput,
    path: &'a [Point],
    arc: bool,
    mut ready: impl FnMut() -> PyResult<bool>,
) -> PyResult<impl Iterator<Item = Vec<Point>> + 'a> {
    let last = path.len() - 1;
    let mut lengths = vec![0.];
    for p in path.windows(2) {
        lengths.push(lengths.last().unwrap() + dist(p[0], p[1]));
    }
    let mut windows = vec![(0, last)];
    if last >= 4 {
        windows.push((1, last - 1));
    }
    // Include partial runs between bends. A legal shortcut in the middle of
    // a trace often has both its whole-wire alternatives blocked by copper.
    for span in [2, 3, 4, 5, 6, 8, 12, 16, 24, 32] {
        if span >= last {
            break;
        }
        let mut detours: Vec<_> = (0..=last - span)
            .map(|a| {
                let b = a + span;
                (lengths[b] - lengths[a] - dist(path[a], path[b]), a, b)
            })
            .collect();
        detours.sort_by(|a, b| b.0.total_cmp(&a.0));
        windows.extend(
            detours
                .into_iter()
                .take(if path.len() <= 24 {
                    path.len()
                } else if span == 2 {
                    16
                } else {
                    4
                })
                .map(|(_, a, b)| (a, b)),
        );
    }
    windows.sort_unstable();
    windows.dedup();
    let old = angles(path);
    let regular_windows = windows.len();
    if arc && old.0 > 1 {
        windows.extend(tangent_windows(&lengths));
    }
    let score = bend_cost(path, arc, old);
    let off_grid = |points: &[Point]| {
        points
            .windows(2)
            .filter(|p| !octilinear(sub(p[1], p[0])))
            .count()
    };
    let old_off_grid = if arc { 0 } else { off_grid(path) };
    let mut candidates = Vec::new();
    for (k, (a, b)) in windows.into_iter().enumerate() {
        if k % 8 == 0 && !ready()? {
            break;
        }
        let tangent = k >= regular_windows;
        let mut choices = if tangent {
            Vec::new()
        } else {
            corners(path[a], path[b], arc)
        };
        let simple = choices.len();
        if tangent {
            tangent_shortcuts(&path[a..=b], lengths[b] - lengths[a], &mut choices);
        } else if old.0 > 2 {
            parallel_shortcuts(&path[a..=b], lengths[b] - lengths[a], arc, &mut choices);
        }
        for (index, middle) in choices.into_iter().enumerate() {
            let trial = [&path[..a], &middle, &path[b + 1..]].concat();
            if !keeps_pad_entries(t, path, &trial) || (!arc && off_grid(&trial) > old_off_grid) {
                continue;
            }
            let new = angles(&trial);
            // Include bends at the seams in the net improvement. A tangent
            // solution must also preserve the length already on a grid axis.
            if new.0 > old.0
                || new.1 > old.1
                || (index >= simple && new.0 == old.0)
                || (tangent && new.2 + EPS < old.2)
            {
                continue;
            }
            let new_score = bend_cost(&trial, arc, new);
            if new_score + 1e-6 < score {
                // Prefer standard headings. Try the tangent fallback only
                // after the ordinary shortcuts have failed.
                let priority = if tangent {
                    -new_score
                } else {
                    score - new_score
                };
                candidates.push((priority, a, b, middle));
            }
        }
    }
    candidates.sort_by(|a, b| b.0.total_cmp(&a.0));
    candidates.dedup();
    Ok(candidates
        .into_iter()
        .map(move |(_, a, b, middle)| [&path[..a], &middle, &path[b + 1..]].concat()))
}

#[derive(Clone, Copy)]
struct Leg {
    trace: usize,
    segment: usize,
    a: Point,
    b: Point,
    axis: Point,
    span: f64,
}

fn trace_legs(trace: usize, t: &TraceInput) -> impl Iterator<Item = Leg> + '_ {
    t.6.windows(2)
        .enumerate()
        .map(move |(segment, p)| {
            let v = sub(p[1], p[0]);
            let dir = unit(v);
            let axis = if dir.0 < -EPS || (dir.0.abs() <= EPS && dir.1 < 0.) {
                mul(dir, -1.)
            } else {
                dir
            };
            Leg {
                trace,
                segment,
                a: p[0],
                b: p[1],
                axis,
                span: norm(v),
            }
        })
        .filter(|l| l.span >= 1.2)
}

fn legs(traces: &[TraceInput]) -> Vec<Leg> {
    traces
        .iter()
        .enumerate()
        .filter_map(|(i, t)| trace_legs(i, t).max_by(|a, b| a.span.total_cmp(&b.span)))
        .collect()
}

fn adjacent(a: Leg, b: Leg, traces: &[TraceInput]) -> Option<f64> {
    if a.trace == b.trace
        || traces[a.trace].1 != traces[b.trace].1
        || cross(a.axis, b.axis).abs() > 0.035
    {
        return None;
    }
    let range = |l: Leg| {
        (
            dot(l.a, a.axis).min(dot(l.b, a.axis)),
            dot(l.a, a.axis).max(dot(l.b, a.axis)),
        )
    };
    let ((x, y), (u, v)) = (range(a), range(b));
    let offset = dot(sub(b.a, a.a), normal(a.axis));
    (y.min(v) - x.max(u) >= 0.55 * a.span.min(b.span) && offset.abs() <= 2.5).then_some(offset)
}

#[cfg(test)]
fn shift(points: &[Point], leg: Leg, offset: f64) -> Vec<Point> {
    if offset.abs() <= EPS {
        return points.to_vec();
    }
    let tangent = unit(sub(leg.b, leg.a));
    let lateral = mul(normal(leg.axis), offset);
    // Retain the original endpoints and use diagonal transitions.
    let ramp = mul(tangent, offset.abs().min(leg.span / 3.));
    let mut out = points[..=leg.segment].to_vec();
    out.extend([
        add(add(leg.a, ramp), lateral),
        add(sub(leg.b, ramp), lateral),
    ]);
    out.extend_from_slice(&points[leg.segment + 1..]);
    out
}

#[cfg(test)]
fn spacing_offsets(traces: &[TraceInput], leg: Leg, all: &[Leg], clearance: f64) -> Option<f64> {
    let mut sides = [-f64::INFINITY, f64::INFINITY];
    for &peer in all {
        let Some(gap) = adjacent(leg, peer, traces) else {
            continue;
        };
        let spacing = clearance + (traces[leg.trace].3 + traces[peer.trace].3) / 2.;
        if gap < 0. {
            sides[0] = sides[0].max(gap + spacing);
        } else {
            sides[1] = sides[1].min(gap - spacing);
        }
    }
    (sides.iter().all(|n| n.is_finite()) && sides[0] < sides[1])
        .then_some((sides[0] + sides[1]) / 2.)
}

fn bus(traces: &[TraceInput], leg: Leg, all: &[Leg], clearance: f64) -> Option<Vec<Point>> {
    let mut group: Vec<_> = all
        .iter()
        .filter_map(|&b| adjacent(leg, b, traces).map(|x| (x, b)))
        .collect();
    if group.is_empty() {
        return None;
    }
    group.push((0., leg));
    group.sort_by(|a, b| a.0.total_cmp(&b.0));
    let i = group.iter().position(|(_, l)| l.trace == leg.trace)?;
    let width = |l: Leg| traces[l.trace].3;
    let available = group.last()?.0
        - group.first()?.0
        - group
            .windows(2)
            .map(|w| (width(w[0].1) + width(w[1].1)) / 2.)
            .sum::<f64>();
    let gap = available / (group.len() - 1) as f64;
    if gap < clearance - EPS {
        return None;
    }
    let offset = group[0].0
        + group[..=i]
            .windows(2)
            .map(|w| gap + (width(w[0].1) + width(w[1].1)) / 2.)
            .sum::<f64>();
    // Place the main leg on the shared axis. The entry and exit remain fixed.
    let reference = if group.len() == 2 {
        group.iter().map(|(_, l)| *l).max_by(|a, b| {
            a.span
                .total_cmp(&b.span)
                .then_with(|| b.trace.cmp(&a.trace))
        })?
    } else {
        group[group.len() / 2].1
    };
    let mut aligned = leg;
    let centre = mul(add(leg.a, leg.b), 0.5);
    let v = unit(sub(leg.b, leg.a));
    aligned.axis = reference.axis;
    let direction = if dot(v, reference.axis) >= 0. {
        reference.axis
    } else {
        mul(reference.axis, -1.)
    };
    aligned.a = sub(centre, mul(direction, leg.span / 2.));
    aligned.b = add(centre, mul(direction, leg.span / 2.));
    if offset.abs() < 0.01 && dist(aligned.a, leg.a) < 0.01 {
        return None;
    }
    // Use the true endpoints for the leads when the central axes differ.
    let track = &traces[leg.trace].6;
    let lateral = mul(normal(aligned.axis), offset);
    let ramp = (offset.abs() + dist(aligned.a, leg.a))
        .max(0.02)
        .min(leg.span / 3.);
    let mut out = track[..=leg.segment].to_vec();
    if !close(track[leg.segment], leg.a) {
        out.push(leg.a);
    }
    out.extend([
        add(add(aligned.a, mul(direction, ramp)), lateral),
        add(sub(aligned.b, mul(direction, ramp)), lateral),
    ]);
    if !close(track[leg.segment + 1], leg.b) {
        out.push(leg.b);
    }
    out.extend_from_slice(&track[leg.segment + 1..]);
    Some(out)
}

fn offset_curve(points: &[Point], offset: f64) -> Vec<Point> {
    let mut out = Vec::with_capacity(points.len());
    for (i, &p) in points.iter().enumerate() {
        let (before, after) = (
            points[i.saturating_sub(1)],
            points[(i + 1).min(points.len() - 1)],
        );
        let a = normal(unit(sub(p, before)));
        let b = normal(unit(sub(after, p)));
        let delta = if i == 0 {
            b
        } else if i == points.len() - 1 {
            a
        } else {
            mul(add(a, b), (1. + dot(a, b)).max(0.35).recip())
        };
        out.push(add(p, mul(delta, offset)));
    }
    out
}

fn shared_curve(
    traces: &[TraceInput],
    leg: Leg,
    all: &[Leg],
    aligned: &[Point],
    clearance: f64,
) -> Option<Vec<Point>> {
    let path = &traces[leg.trace].6;
    let a = path[0];
    let b = *path.last()?;
    let normal_axis = normal(leg.axis);
    let proposed_axis = dot(sub(aligned[leg.segment + 1], leg.a), normal_axis);
    let mut peers: Vec<_> = all
        .iter()
        .filter_map(|&peer| {
            adjacent(leg, peer, traces).map(|offset| ((offset - proposed_axis).abs(), offset, peer))
        })
        .collect();
    peers.sort_by(|a, b| a.0.total_cmp(&b.0));
    for (_, offset, peer) in peers {
        let guide = &traces[peer.trace].6;
        if guide.len() < 3 {
            continue;
        }
        let forward = dist(guide[0], a) + dist(*guide.last()?, b)
            <= dist(guide[0], b) + dist(*guide.last()?, a);
        let mut guide = guide.clone();
        if !forward {
            guide.reverse();
        }
        let direction = unit(sub(guide[guide.len() - 1], guide[0]));
        let sign = dot(direction, leg.axis).signum();
        let lateral = proposed_axis - offset;
        if lateral.abs() < clearance + (traces[leg.trace].3 + traces[peer.trace].3) / 2. - EPS {
            continue;
        }
        let shifted = offset_curve(&guide, lateral * sign);
        if dist(a, shifted[0]) > 0.5 || dist(b, *shifted.last()?) > 0.5 {
            continue;
        }
        let mut curve = vec![a];
        curve.extend(shifted);
        curve.push(b);
        curve.dedup_by(|p, q| close(*p, *q));
        return Some(curve);
    }
    None
}

fn via_edit(via: Via, vias: &[Via], traces: &[TraceInput]) -> Option<Option<Point>> {
    let (id, net, at, radius, fixed) = via;
    if fixed {
        return None;
    }
    let used = traces
        .iter()
        .any(|t| t.8.is_some_and(|(a, b)| a == id || b == id));
    let touched: HashSet<_> = traces
        .iter()
        .filter(|t| {
            t.2 == net
                && t.6
                    .windows(2)
                    .any(|p| distance_segment(at, p[0], p[1]) <= radius + t.3 / 2.)
        })
        .map(|t| t.1)
        .collect();
    if !used && touched.len() < 2 {
        return Some(None);
    }
    for (across, along) in [(0, 1), (1, 0)] {
        let axis = |p: Point, i: usize| if i == 0 { p.0 } else { p.1 };
        let mut row: Vec<_> = vias
            .iter()
            .filter_map(|&(other, _, p, _, _)| {
                (other != id
                    && (axis(p, across) - axis(at, across)).abs() <= 0.18
                    && (axis(p, along) - axis(at, along)).abs() < 2.5)
                    .then_some(axis(p, across))
            })
            .collect();
        if row.len() < 2 {
            continue;
        }
        row.sort_by(f64::total_cmp);
        let target = row[row.len() / 2];
        if (target - axis(at, across)).abs() >= 0.015 {
            return Some(Some(if across == 0 {
                (target, at.1)
            } else {
                (at.0, target)
            }));
        }
    }
    None
}

fn widen(trace: &TraceInput) -> Option<f64> {
    (trace.5 && !trace.4).then_some(trace.3 * 1.25)
}

fn metrics(traces: &[TraceInput], vias: &[Via]) -> Metrics {
    let mut bends = 0;
    let mut bend_counts = Vec::with_capacity(traces.len());
    let mut max_bends = 0;
    let mut acute = 0;
    let mut square = 0.;
    let mut total = 0.;
    let mut entries = 0;
    let mut bad_entries = 0;
    for t in traces {
        let (n, a, s) = angles(&t.6);
        bends += n;
        bend_counts.push(n);
        max_bends = max_bends.max(n);
        acute += a;
        square += s;
        total += length(&t.6);
        for (reverse, pad) in [(false, &t.7 .0), (true, &t.7 .1)] {
            if let Some(pad) = pad {
                entries += 1;
                bad_entries += usize::from(off_axis(&t.6, pad, reverse));
            }
        }
    }
    let all = legs(traces);
    let gaps: Vec<_> = all
        .iter()
        .filter_map(|&a| {
            all.iter()
                .filter_map(|&b| {
                    adjacent(a, b, traces).and_then(|gap| {
                        (gap > 0. && traces[a.trace].2 != traces[b.trace].2)
                            .then_some(gap - (traces[a.trace].3 + traces[b.trace].3) / 2.)
                    })
                })
                .min_by(f64::total_cmp)
        })
        .collect();
    let deviation = (!gaps.is_empty()).then(|| {
        let n = gaps.len() as f64;
        let mean = gaps.iter().sum::<f64>() / n;
        (gaps.iter().map(|x| (x - mean).powi(2)).sum::<f64>() / n).sqrt()
    });
    bend_counts.sort_unstable();
    let p95 = bend_counts
        .get((bend_counts.len() * 95).div_ceil(100).saturating_sub(1))
        .copied()
        .unwrap_or(0);
    let median = if bend_counts.is_empty() {
        0.
    } else {
        let n = bend_counts.len();
        (bend_counts[(n - 1) / 2] as f64 + bend_counts[n / 2] as f64) / 2.
    };
    let (weighted_gap, parallel_length) = Corridors::new(traces).spacing(traces);
    Metrics(
        vias.len(),
        bends as f64 / traces.len().max(1) as f64,
        max_bends,
        square / total.max(EPS) * 100.,
        acute,
        deviation,
        bad_entries,
        entries,
        total,
        p95,
        weighted_gap,
        parallel_length,
        median,
    )
}

fn via_proposal(via: Via, target: Point, traces: &[TraceInput]) -> Option<Vec<TraceEdit>> {
    let mut edits = Vec::new();
    for t in traces.iter().filter(|t| t.2 == via.1) {
        let mut points = t.6.clone();
        let last = points.len() - 1;
        let mut moved = false;
        for i in [0, last] {
            if dist(points[i], via.2) < 1e-4 {
                if t.4 {
                    return None;
                }
                points[i] = target;
                moved = true;
            }
        }
        if moved {
            edits.push((t.0, points));
        }
    }
    (!edits.is_empty()).then_some(edits)
}

fn segment_gap(a: Point, b: Point, c: Point, d: Point) -> f64 {
    let (ab, cd) = (sub(b, a), sub(d, c));
    let divisor = cross(ab, cd);
    if divisor.abs() > EPS {
        let ac = sub(c, a);
        if (0. ..=1.).contains(&(cross(ac, cd) / divisor))
            && (0. ..=1.).contains(&(cross(ac, ab) / divisor))
        {
            return 0.;
        }
    }
    distance_segment(a, c, d)
        .min(distance_segment(b, c, d))
        .min(distance_segment(c, a, b))
        .min(distance_segment(d, a, b))
}

fn box_gap(a: Point, b: Point, bounds: [f64; 4]) -> f64 {
    let [x0, y0, x1, y1] = bounds;
    let inside = |p: Point| (x0..=x1).contains(&p.0) && (y0..=y1).contains(&p.1);
    if inside(a) || inside(b) {
        return 0.;
    }
    [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
        .windows(2)
        .map(|p| segment_gap(a, b, p[0], p[1]))
        .fold(f64::INFINITY, f64::min)
}

struct ViaWindow<'a> {
    via: Via,
    layers: Vec<usize>,
    traces: Vec<&'a TraceInput>,
    neighbors: Vec<Via>,
    fixed: Vec<&'a FixedCopper>,
    width: f64,
    clearance: f64,
}

impl<'a> ViaWindow<'a> {
    fn around(
        via: Via,
        traces: &'a [TraceInput],
        vias: &[Via],
        fixed: &'a [FixedCopper],
        clearance: f64,
    ) -> Option<Self> {
        let attached: Vec<_> = traces
            .iter()
            .filter(|t| t.8.is_some_and(|(a, b)| a == via.0 || b == via.0))
            .collect();
        let mut layers: Vec<_> = attached.iter().map(|t| t.1).collect();
        layers.sort_unstable();
        layers.dedup();
        if layers.len() < 2 || attached.iter().any(|t| t.4) {
            return None;
        }
        let width = attached.iter().map(|t| t.3).fold(f64::INFINITY, f64::min);
        let reach = (via.3 + width + clearance) * 6.;
        let (x, y) = via.2;
        let bounds = [x - reach, y - reach, x + reach, y + reach];
        let overlaps = |b: &[f64; 4]| {
            b[0] <= bounds[2] && b[2] >= bounds[0] && b[1] <= bounds[3] && b[3] >= bounds[1]
        };
        let traces: Vec<_> = traces
            .iter()
            .filter(|t| {
                layers.contains(&t.1)
                    && t.6.windows(2).any(|p| {
                        overlaps(&[
                            p[0].0.min(p[1].0),
                            p[0].1.min(p[1].1),
                            p[0].0.max(p[1].0),
                            p[0].1.max(p[1].1),
                        ])
                    })
            })
            .collect();
        let neighbors: Vec<_> = vias
            .iter()
            .copied()
            .filter(|v| v.0 != via.0 && dist(v.2, via.2) <= reach + v.3)
            .collect();
        let fixed: Vec<_> = fixed
            .iter()
            .filter(|(on, b)| on.iter().any(|l| layers.contains(l)) && overlaps(b))
            .collect();
        (!neighbors.is_empty() || traces.iter().any(|t| t.2 != via.1)).then_some(Self {
            via,
            layers,
            traces,
            neighbors,
            fixed,
            width,
            clearance,
        })
    }

    fn room(&self, at: Point, edits: &[TraceEdit]) -> (usize, f64) {
        let pitch = self.width + self.clearance;
        let mut usable = 0;
        let mut best: f64 = 0.;
        for axis in [(1., 0.), (0., 1.), unit((1., 1.)), unit((-1., 1.))] {
            for offset in [-1.15_f64, -0.75, -0.40, 0.40, 0.75, 1.15] {
                let shift = offset.signum() * self.via.3 + offset * pitch;
                let mid = add(self.via.2, mul(normal(axis), shift));
                let (a, b) = (
                    sub(mid, mul(axis, 2. * pitch)),
                    add(mid, mul(axis, 2. * pitch)),
                );
                let mut gap = (distance_segment(at, a, b) - self.via.3).min(1.5 * pitch);
                for &(_, _, center, radius, _) in &self.neighbors {
                    gap = gap.min(distance_segment(center, a, b) - radius);
                }
                for (_, bounds) in &self.fixed {
                    gap = gap.min(box_gap(a, b, *bounds));
                }
                for trace in &self.traces {
                    let path = edits
                        .iter()
                        .find(|(wire, _)| *wire == trace.0)
                        .map_or(&trace.6, |e| &e.1);
                    for p in path.windows(2) {
                        gap = gap.min(segment_gap(a, b, p[0], p[1]) - trace.3 / 2.);
                    }
                }
                let width = 2. * (gap - self.clearance).max(0.);
                usable += usize::from(width + EPS >= self.width);
                best = best.max(width);
            }
        }
        (usable, best)
    }
}

fn corridor_targets(window: &ViaWindow<'_>, vias: &[Via], traces: &[TraceInput]) -> Vec<Point> {
    let at = window.via.2;
    let step = (window.width + window.clearance).min(window.via.3 + window.clearance);
    let mut targets = Vec::new();
    if let Some(Some(row)) = via_edit(window.via, vias, traces) {
        targets.push(row);
    }
    for direction in [(1., 0.), (0., 1.), unit((1., 1.)), unit((-1., 1.))] {
        for offset in [-1., -0.5, 0.5, 1.] {
            targets.push(add(at, mul(direction, step * offset)));
        }
    }
    targets
}

#[allow(clippy::too_many_arguments)]
fn adjust_via_corridors(
    traces: &mut [TraceInput],
    vias: &mut Vec<Via>,
    fixed: &[FixedCopper],
    index: &HashMap<i64, usize>,
    clearance: f64,
    preserves: impl Fn(usize, usize, &[Point]) -> bool,
    ready: &Bound<'_, PyAny>,
    preview: &Bound<'_, PyAny>,
    commit: &Bound<'_, PyAny>,
) -> PyResult<(usize, usize, Vec<CorridorChange>)> {
    vias::adjust(
        traces, vias, fixed, index, clearance, preserves, ready, preview, commit,
    )
}
#[pyfunction]
#[allow(clippy::too_many_arguments)]
#[pyo3(signature=(traces, vias, fixed, input, enabled, arc, clearance, breathing, quantum, ready, preview, commit, progress=None, organize=false,reconstruct=false,seconds=None,roads=None,constrained=false,collective=false,collective_only=false,master=None,model25=0,faixas37=false,gestao38=false))]
pub fn humanize(
    mut traces: Vec<TraceInput>,
    mut vias: Vec<Via>,
    fixed: Vec<FixedCopper>,
    input: Vec<PyReadonlyArray3<'_, f64>>,
    enabled: [bool; 6],
    arc: bool,
    clearance: f64,
    breathing: f64,
    quantum: f64,
    ready: &Bound<'_, PyAny>,
    preview: &Bound<'_, PyAny>,
    commit: &Bound<'_, PyAny>,
    progress: Option<&Bound<'_, PyAny>>,
    organize: bool,
    reconstruct: bool,
    seconds: Option<f64>,
    roads: Option<(f64, f64, f64, f64)>,
    constrained: bool,
    collective: bool,
    collective_only: bool,
    master: Option<&Bound<'_, PyAny>>,
    model25: u8,
    faixas37: bool,
    gestao38: bool,
) -> PyResult<(Metrics, Metrics, Vec<Phase>, Vec<CorridorChange>)> {
    let clock = Instant::now();
    // During supervised finishing, ready() owns the single optimization
    // deadline. Disable the organizer's internal fractional timers as well.
    let gestao38 = gestao38 && reconstruct && !collective_only;
    let budget = if gestao38 { f64::INFINITY } else { seconds.unwrap_or(f64::INFINITY) };
    traces.retain(|t| t.6.len() >= 2);
    traces.sort_by_key(|t| t.0);
    let index: HashMap<_, _> = traces.iter().enumerate().map(|(i, t)| (t.0, i)).collect();
    let mut gates = Vec::new();
    for layer in input {
        if layer.shape()[1..] != [2, 2] {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "expected gate coordinates with shape N×2×2",
            ));
        }
        let mut mapping = Gates::default();
        for row in layer.as_array().outer_iter() {
            mapping.push((row[[0, 0]], row[[0, 1]]), (row[[1, 0]], row[[1, 1]]));
        }
        gates.push(mapping);
    }
    let baseline: Vec<_> = traces
        .iter()
        .map(|t| gates.get(t.1).map(|g| g.crossings(&t.6, quantum)))
        .collect();
    let reconstruct = organize && reconstruct && !arc;
    let live = std::cell::RefCell::new(baseline.clone());
    let preserves = |idx: usize, layer: usize, path: &[Point]| {
        gates
            .get(layer)
            .zip(live.borrow()[idx].as_ref())
            .is_some_and(|(g, old)| g.crossings(path, quantum) == *old)
    };
    let before = metrics(&traces, &vias);
    let layer_metrics = |items: &[TraceInput]| -> Vec<(Metrics, [f64; 5])> {
        (0..gates.len())
            .map(|layer| {
                let subset: Vec<_> = items.iter().filter(|t| t.1 == layer).cloned().collect();
                (metrics(&subset, &[]), refine::axes(&subset))
            })
            .collect()
    };
    let original_layers = progress.map(|_| layer_metrics(&traces));
    let mut totals = [(0usize, 0usize, 0.0); 6];
    let mut ran = [false; 6];
    let mut corridors = Vec::new();
    let mut bus_lanes = HashMap::<i64, Vec<(Point, Point)>>::new();
    let mut completed = HashSet::new();
    let mut seen_geometry = HashSet::new();
    let mut sweep = 0usize;
    let mut best_quality = refine::quality(&before, quantum);
    let mut best_layout = organize.then(|| {
        (
            if reconstruct {
                energy::energy(&traces, &vias, &before, before.8, clearance)
            } else {
                organizer::score(&before, &vias, before.8, clearance)
            },
            traces.clone(),
            vias.clone(),
        )
    });
    let mut stale = 0;
    let mut active: Option<HashSet<usize>> = None;
    stage25(progress,model25,0,"base")?;
    let mut length_ceiling: Vec<_> = traces.iter().map(|t| length(&t.6)).collect();
    loop {
        if collective_only {break;}
        sweep += 1;
        let mut gains = 0;
        let mut touched = HashSet::new();
        let mut previous_cells = HashSet::new();
        if organize {
            let origin = &traces;
            let bounded = |idx: usize, layer: usize, path: &[Point]| {
                if reconstruct {
                    origin[idx].1 == layer && energy::local(&origin[idx], path, clearance)
                } else {
                    preserves(idx, layer, path)
                }
            };
            let mut work = traces.clone();
            let changes = organizer::organize(
                &mut work,
                &mut vias,
                &index,
                enabled,
                arc,
                clearance,
                before.8,
                &fixed,
                clock,
                budget,
                &bounded,
                ready,
                preview,
                commit,
                progress,
                reconstruct,
                sweep,
                &mut totals,
                &mut ran,
            )?;
            traces = work;
            if reconstruct {
                let mut live = live.borrow_mut();
                for &idx in &changes {
                    let t = &traces[idx];
                    live[idx] = gates.get(t.1).map(|g| g.crossings(&t.6, quantum));
                }
            }
            gains += changes.len();
            touched.extend(changes);
        }
        // Start with inexpensive whole-wire improvements. Do the detailed
        // shortcut sweep after neighbouring lanes and terminals have settled.
        // Space the resulting straight runs, not bends we intend to remove.
        for (step, phase) in [1, 3, 2, 1, 0, VIA_PHASE, 5].into_iter().enumerate() {
            let first_pass = step == 0;
            if first_pass
                && (sweep != 1 || !(enabled[0] || enabled[2] || enabled[3] || enabled[VIA_PHASE]))
            {
                continue;
            }
            if !enabled[phase] || !ready.call0()?.is_truthy()? {
                continue;
            }
            let start = Instant::now();
            ran[phase] = true;
            if phase == VIA_PHASE {
                if sweep > 1 {
                    continue;
                }
                if let Some(report) = progress {
                    report.call1(("region", sweep, phase, Option::<(usize, f64, f64)>::None))?;
                }
                let (attempts, accepted, changes) = adjust_via_corridors(
                    &mut traces,
                    &mut vias,
                    &fixed,
                    &index,
                    clearance,
                    &preserves,
                    ready,
                    preview,
                    commit,
                )?;
                corridors = changes;
                gains += accepted;
                for (via, _, _, _, _, _) in &corridors {
                    touched.extend(
                        traces.iter().enumerate().filter_map(|(i, t)| {
                            t.8.filter(|(a, b)| a == via || b == via).map(|_| i)
                        }),
                    );
                }
                totals[phase].0 += attempts;
                totals[phase].1 += accepted;
                totals[phase].2 += start.elapsed().as_secs_f64();
                continue;
            }
            let corridor_index = matches!(phase, 0 | 2).then(|| Corridors::new(&traces));
            let mut attempts = 0;
            let mut accepted = 0;
            let mut bus_originals = Vec::new();
            let coupled = corridor_index.as_ref().filter(|_| phase == 2);
            let mut regions = refine::region_batches(&traces, coupled, clearance);
            if let Some(indices) = &active {
                regions.retain(|region| region.units.iter().flatten().any(|i| indices.contains(i)));
            }
            for batch in refine::audit_batches(regions) {
                if !ready.call0()?.is_truthy()? {
                    break;
                }
                if let Some(report) = progress {
                    let (layer, x, y) = batch.region;
                    let pitch = refine::region_pitch(clearance);
                    report.call1((
                        "region",
                        sweep,
                        phase,
                        (layer, f64::from(x) * pitch, f64::from(y) * pitch),
                    ))?;
                }
                let mut edits: Vec<TraceEdit> = Vec::new();
                let mut widths: Vec<WidthEdit> = Vec::new();
                for &i in batch.units.iter().flatten() {
                    let t = &traces[i];
                    if !ready.call0()?.is_truthy()? {
                        break;
                    }
                    if t.4 || completed.contains(&(phase, t.0)) {
                        continue;
                    }
                    if phase == 5 {
                        if let Some(width) = widen(t) {
                            for fraction in [1., 0.5, 0.25] {
                                let width = t.3 + (width - t.3) * fraction;
                                attempts += 1;
                                if preview
                                    .call1((t.0, &t.6, width, false, true))?
                                    .is_truthy()?
                                {
                                    widths.push((t.0, width));
                                    break;
                                }
                            }
                        }
                        continue;
                    }
                    if first_pass {
                        for path in style::trunks(t, arc) {
                            if !ready.call0()?.is_truthy()? {
                                break;
                            }
                            attempts += 1;
                            if preserves(i, t.1, &path)
                                && preview.call1((t.0, &path, t.3, false, true))?.is_truthy()?
                            {
                                edits.push((t.0, path));
                                break;
                            }
                        }
                        continue;
                    }
                    if phase == 1 {
                        let mut current = t.6.clone();
                        let mut turns = angles(&current).0;
                        let mut seen = HashSet::new();
                        let mut physical_trials = 0;
                        let mut seen_paths = HashSet::new();
                        let lanes: Vec<_> = bus_lanes
                            .get(&t.0)
                            .into_iter()
                            .flatten()
                            .copied()
                            .filter(|&lane| corridors::covers(&current, lane))
                            .collect();
                        while turns > 0
                            && seen.len() < GATE_TRIALS_PER_WIRE
                            && physical_trials < COPPER_TRIALS_PER_WIRE
                            && ready.call0()?.is_truthy()?
                        {
                            let original = grid_points(&current, quantum);
                            let copper_limit = COPPER_TRIALS_PER_WIRE
                                .min(physical_trials + COPPER_TRIALS_PER_PASS);
                            let mut improved = None;
                            for path in
                                simplifications(t, &current, arc, || ready.call0()?.is_truthy())?
                            {
                                if seen.len() >= GATE_TRIALS_PER_WIRE
                                    || physical_trials >= copper_limit
                                    || !ready.call0()?.is_truthy()?
                                {
                                    break;
                                }
                                let path = if organize {
                                    organizer::compass::coalesce(path)
                                } else {
                                    path
                                };
                                let grid = grid_points(&path, quantum);
                                if (sweep > 1 && length(&path) > length_ceiling[i] + quantum)
                                    || seen_geometry.contains(&(phase, t.0, grid.clone()))
                                    || !seen.insert(shortcut_key(&original, &grid))
                                    || !seen_paths.insert(grid)
                                {
                                    continue;
                                }
                                attempts += 1;
                                if (organize
                                    && !organizer::compass::preserves_headings(&current, &path))
                                    || !lanes.iter().all(|&lane| corridors::covers(&path, lane))
                                    || !preserves(i, t.1, &path)
                                {
                                    continue;
                                }
                                physical_trials += 1;
                                if preview.call1((t.0, &path, t.3, false, true))?.is_truthy()? {
                                    improved = Some(path);
                                    break;
                                }
                            }
                            let Some(path) = improved else { break };
                            current = path;
                            let next = angles(&current).0;
                            if next >= turns {
                                break;
                            }
                            turns = next;
                        }
                        if current != t.6 {
                            edits.push((t.0, current));
                        }
                        continue;
                    }
                    let mut choices = Vec::new();
                    match phase {
                        0 => {
                            choices = corridor_index.as_ref().unwrap().breathing(
                                &traces,
                                i,
                                clearance,
                                breathing,
                                |trial| -> PyResult<bool> {
                                    attempts += 1;
                                    Ok(ready.call0()?.is_truthy()?
                                        && preserves(i, t.1, trial)
                                        && preview
                                            .call1((t.0, trial, t.3, false, false))?
                                            .is_truthy()?)
                                },
                            )?;
                            choices.retain(|p| keeps_pad_entries(t, &t.6, p));
                        }
                        2 => {
                            choices = corridor_index
                                .as_ref()
                                .unwrap()
                                .choices(&traces, i, clearance);
                            choices.retain(|p| keeps_pad_entries(t, &t.6, p));
                        }
                        3 => {
                            choices = pad_entries(t, arc);
                        }
                        _ => {}
                    }
                    for path in choices {
                        if !ready.call0()?.is_truthy()? {
                            break;
                        }
                        attempts += 1;
                        if path != t.6
                            && (!organize || organizer::compass::preserves_headings(&t.6, &path))
                            && (sweep == 1 || length(&path) <= length_ceiling[i] + quantum)
                            && !seen_geometry.contains(&(phase, t.0, grid_points(&path, quantum)))
                            && angles(&path).1 <= angles(&t.6).1
                            && bus_lanes.get(&t.0).into_iter().flatten().all(|&lane| {
                                !corridors::covers(&t.6, lane) || corridors::covers(&path, lane)
                            })
                            && preserves(i, t.1, &path)
                            && preview
                                .call1((t.0, &path, t.3, phase == 3, true))?
                                .is_truthy()?
                        {
                            edits.push((t.0, path));
                            break;
                        }
                    }
                }
                let proposed: HashSet<_> = edits
                    .iter()
                    .map(|e| index[&e.0])
                    .chain(widths.iter().map(|w| index[&w.0]))
                    .collect();
                let active: Vec<Vec<_>> = batch
                    .units
                    .into_iter()
                    .map(|unit| unit.into_iter().filter(|i| proposed.contains(i)).collect())
                    .filter(|unit: &Vec<_>| !unit.is_empty())
                    .collect();
                let saved = refine::salvage(&active, |units| -> PyResult<_> {
                    if !ready.call0()?.is_truthy()? {
                        return Ok(None);
                    }
                    let ids: HashSet<_> = units.iter().flatten().map(|&i| traces[i].0).collect();
                    let lines: Vec<_> = edits.iter().filter(|e| ids.contains(&e.0)).collect();
                    let wide: Vec<_> = widths.iter().filter(|w| ids.contains(&w.0)).collect();
                    Ok(Some(
                        commit
                            .call1((phase, lines, Vec::<ViaEdit>::new(), wide))?
                            .is_truthy()?,
                    ))
                })?;
                let kept: HashSet<_> = saved.into_iter().map(|i| traces[i].0).collect();
                if !kept.is_empty() {
                    accepted += kept.len();
                    touched.extend(kept.iter().map(|id| index[id]));
                    for (id, path) in edits.into_iter().filter(|e| kept.contains(&e.0)) {
                        let old = std::mem::replace(&mut traces[index[&id]].6, path);
                        previous_cells.extend(refine::visited(
                            traces[index[&id]].1,
                            &old,
                            refine::region_pitch(clearance),
                        ));
                        seen_geometry.insert((phase, id, grid_points(&old, quantum)));
                        if phase == 0 {
                            completed.insert((phase, id));
                        }
                        if phase == 2 {
                            bus_originals.push((id, old));
                        }
                    }
                    for (id, width) in widths.into_iter().filter(|w| kept.contains(&w.0)) {
                        traces[index[&id]].3 = width;
                        completed.insert((phase, id)); // one deliberate widening per wire
                    }
                }
            }
            if !bus_originals.is_empty() {
                let aligned = Corridors::new(&traces);
                for (id, path) in bus_originals {
                    bus_lanes
                        .entry(id)
                        .or_default()
                        .extend(aligned.new_lanes(index[&id], &path));
                }
            }
            gains += accepted;
            totals[phase].0 += attempts;
            totals[phase].1 += accepted;
            totals[phase].2 += start.elapsed().as_secs_f64();
        }
        if let Some((best, lines, holes)) = &mut best_layout {
            if gestao38 && gains == 0 {
                // No committed batch. Reuse the exact incumbent's score.
                if let Some(p) = progress {
                    p.call1(("rank", sweep, *best, *best, false))?;
                }
                break;
            }
            let current = metrics(&traces, &vias);
            let score = if reconstruct {
                energy::energy(&traces, &vias, &current, before.8, clearance)
            } else {
                organizer::score(&current, &vias, before.8, clearance)
            };
            let improved = if reconstruct {
                score + EPS < *best && current.4 <= before.4 && current.8 <= before.8 * 1.06 + EPS
            } else {
                organizer::compass::better(
                    &current,
                    &metrics(lines, holes),
                    before.8 * 1.04,
                    &vias,
                    holes,
                )
            };
            if let Some(p) = progress {
                p.call1(("rank", sweep, *best, score, improved))?;
            }
            if !improved {
                traces = lines.clone();
                vias = holes.clone();
                break;
            }
            *best = score;
            *lines = traces.clone();
            *holes = vias.clone();
        }
        if !gestao38 && reconstruct
            && enabled[2]
            && roads.is_some_and(|x| x.2 > 0.)
            && clock.elapsed().as_secs_f64() >= 0.75 * budget
        {
            break;
        }
        if gains == 0 || !ready.call0()?.is_truthy()? {
            break;
        }
        if sweep == 1 {
            for (max_length, t) in length_ceiling.iter_mut().zip(&traces) {
                *max_length = max_length.max(length(&t.6));
            }
        }
        if !organize {
            let key = refine::quality(&metrics(&traces, &vias), quantum);
            if key < best_quality {
                best_quality = key;
                stale = 0;
            } else {
                stale += 1;
                if gestao38 || stale >= 2 {
                    break;
                }
            }
        } else if !gestao38 && sweep >= 12 {
            break;
        }
        active = Some(refine::neighbours(
            &traces,
            &touched,
            previous_cells,
            clearance,
        ));
    }
    stage25(progress,model25,1,"estradas")?;
    if !collective_only && reconstruct && enabled[2] && (!gestao38 || ready.call0()?.is_truthy()?) {
        if let Some(settings) = roads.filter(|x| x.2 > 0.) {
            if let Some(p) = progress {
                for (layer, (metrics, _)) in layer_metrics(&traces).into_iter().enumerate() {
                    p.call1(("road_before", layer, metrics))?;
                }
            }
            roads::finish(
                &mut traces,
                &vias,
                &fixed,
                settings,
                clearance,
                before.8,
                ready,
                preview,
                commit,
                progress,
                sweep,
                &mut totals,
            )?;
        }
    }
    stage25(progress,model25,2,"restricoes")?;
    let mut extra_phase = None;
    if !collective_only && constrained && ready.call0()?.is_truthy()? {
        let started = Instant::now();
        if let Some(p) = progress {
            p.call1(("region", sweep, 6, 0))?;
        }
        let (attempts, accepted) = constrained::run(
            &mut traces, &gates, quantum, clearance, arc, ready, preview, commit,
        )?;
        extra_phase = Some((6, attempts, accepted, started.elapsed().as_secs_f64()));
    }
    stage25(progress,model25,3,"coletivo")?;
    let mut final_phase = None;
    if collective && reconstruct && ready.call0()?.is_truthy()? {
        if let Some(p)=progress {p.call1(("region",sweep,7,0))?;}
        final_phase=Some(collective::run(&mut traces,&mut vias,enabled,clearance,ready,preview,commit,progress)?);
    }
    stage25(progress,model25,4,"projecao")?;
    let mut masters=None;
    if let Some(test)=master {
        if collective && reconstruct && ready.call0()?.is_truthy()? {
            if let Some(p)=progress {p.call1(("region",sweep,8,0))?;}
            masters=Some(collective::master::run(&mut traces,&mut vias,enabled,clearance,ready,test,commit,progress,model25,&fixed,&gates,quantum,faixas37)?);
        }
    }
    if reconstruct {
        if let Some(p) = progress {
            let changes: Vec<_> = traces
                .iter()
                .enumerate()
                .filter_map(|(i, t)| {
                    let signature = gates.get(t.1)?.crossings(&t.6, quantum);
                    (Some(&signature) != baseline[i].as_ref())
                        .then_some((t.0, t.1 as i64, signature))
                })
                .collect();
            p.call1(("crossings", changes))?;
        }
    }
    let mut reports: Vec<Phase> = [0, 2, 3, VIA_PHASE, 1, 5]
        .into_iter()
        .filter(|&p| ran[p])
        .map(|p| (p, totals[p].0, totals[p].1, totals[p].2))
        .collect();
    reports.extend(extra_phase);
    reports.extend(final_phase);
    reports.extend(masters);
    if let (Some(report), Some(old)) = (progress, original_layers) {
        for (layer, ((before, axes_before), (after, axes_after))) in
            old.into_iter().zip(layer_metrics(&traces)).enumerate()
        {
            report.call1(("layer", layer, before, after, axes_before, axes_after))?;
        }
    }
    Ok((before, metrics(&traces, &vias), reports, corridors))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn median_counts_one_sampled_arc_and_averages_both_middle_traces() {
        let straight = trace(1, 0.);
        let mut curved = trace(2, 0.);
        curved.6 = arc_corner((0., 0.), (2., 0.), (2., 2.));
        let mut angular = trace(3, 0.);
        angular.6 = vec![(0., 0.), (1., 0.), (1., 1.), (2., 1.)];
        let pair = metrics(&[curved.clone(), angular.clone()], &[]);
        assert_eq!(pair.9, 2);
        assert_eq!(pair.12, 1.5);
        assert_eq!(metrics(&[angular, straight, curved], &[]).12, 1.);
        assert_eq!(metrics(&[], &[]).12, 0.);
    }

    #[test]
    fn a_sampled_arc_counts_as_one_bend() {
        let path: Vec<_> = (0..=16)
            .map(|i| {
                let (y, x) = (std::f64::consts::FRAC_PI_2 * f64::from(i) / 16.).sin_cos();
                (x, y)
            })
            .collect();
        assert_eq!(angles(&path).0, 1);
        assert_eq!(angles(&arc_corner((0., 0.), (2., 0.), (2., 2.))).0, 1);
        assert_eq!(angles(&[(0., 0.), (1., 0.), (1., 1.), (2., 1.)]).0, 2);
    }

    #[test]
    fn fixed_copper_on_either_layer_restricts_continuous_via_corridors() {
        let via = (1i64, 4i64, (0., 0.), 0.2, false);
        let mut left = trace(20, 0.);
        left.2 = via.1;
        left.6 = vec![(-2., 0.), (0., 0.)];
        left.8 = Some((7, via.0));
        let mut lower = left.clone();
        lower.0 = 21;
        lower.1 = 1;
        let traces = [left, lower];
        let occupied = (2, 5, (0.9, -0.25), 0.2, true);
        let vias = [via, occupied];
        let open = ViaWindow::around(via, &traces, &vias, &[], 0.1).unwrap();
        let fixed = [(vec![1], [-2., -0.45, 2., -0.35])];
        let window = ViaWindow::around(via, &traces, &vias, &fixed, 0.1).unwrap();
        assert!(open.room(via.2, &[]).0 > window.room(via.2, &[]).0);
        assert!(corridor_targets(&window, &vias, &traces)
            .into_iter()
            .any(|at| {
                let edits = via_proposal(via, at, &traces).unwrap();
                window.room(at, &edits).0 > window.room(via.2, &[]).0
            }));
    }

    fn trace(id: i64, y: f64) -> TraceInput {
        (
            id,
            0,
            id,
            0.2,
            false,
            true,
            vec![(0., y), (6., y)],
            (None, None),
            None,
        )
    }

    #[test]
    fn spacing_is_centred_between_neighbours() {
        let tracks = vec![trace(0, 0.), trace(1, 0.6), trace(2, 2.)];
        let all = legs(&tracks);
        let offset = spacing_offsets(&tracks, all[1], &all, 0.2).unwrap();
        assert!((offset - 0.4).abs() < EPS);
        assert!((shift(&tracks[1].6, all[1], offset)[1].1 - 1.).abs() < EPS);
    }

    #[test]
    fn avoids_acute_zigzags_and_off_axis_segments() {
        let zigzag = [(0., 0.), (1., 0.4), (0.8, 0.9), (2., 1.)];
        let best = corners(zigzag[0], zigzag[3], false)
            .into_iter()
            .filter(|p| p.windows(2).all(|q| octilinear(sub(q[1], q[0]))))
            .find(|p| angles(p).1 == 0)
            .unwrap();
        assert!(bend_score(&best, false) < bend_score(&zigzag, false));
        let circle = arc_corner((0., 0.), (2., 0.), (2., 2.));
        assert!(circle[1..10]
            .iter()
            .all(|&p| (dist(p, (1.5, 0.5)) - 0.5).abs() < EPS));
    }

    #[test]
    fn bus_spacing_uses_shared_legs() {
        let tracks = vec![trace(0, 0.), trace(1, 0.6), trace(2, 2.)];
        let all = legs(&tracks);
        let path = bus(&tracks, all[1], &all, 0.2).unwrap();
        assert!((path[1].1 - 1.).abs() < EPS);
        assert!(close(path[0], tracks[1].6[0]) && close(*path.last().unwrap(), tracks[1].6[1]));
    }

    #[test]
    fn partial_middle_run_uses_only_its_shared_corridor() {
        let mut tracks = vec![trace(0, 0.), trace(1, 0.6), trace(2, 2.), trace(3, 0.9)];
        tracks[1].6 = vec![(-2., -10.), (-2., 0.6), (8., 0.6), (8., 6.)];
        tracks[3].1 = 1;
        let corridors = Corridors::new(&tracks);
        let choices = corridors.choices(&tracks, 1, 0.2);
        let path = &choices[0];
        assert_eq!(path[..2], tracks[1].6[..2]);
        assert_eq!(path[path.len() - 2..], tracks[1].6[2..]);
        assert!(covers_run(path, (0.4, 1.), (5.6, 1.)));
        assert!(covers_run(path, (-2., 0.6), (0., 0.6)) && covers_run(path, (6., 0.6), (8., 0.6)));
        let (deviation, shared) = corridors.spacing(&tracks);
        assert!((deviation.unwrap() - 0.4).abs() < EPS);
        assert!((shared - 12.).abs() < EPS);
        tracks[1].6 = path.clone();
        assert!(Corridors::new(&tracks).spacing(&tracks).0.unwrap() < 0.4);
    }

    fn covers_run(path: &[Point], a: Point, b: Point) -> bool {
        corridors::covers(path, (a, b))
    }

    #[test]
    fn repeated_shortcut_on_an_unchanged_section_has_the_same_key() {
        let before = [(0, 0), (1, 0), (2, 1), (3, 0), (4, 0), (5, 2)];
        let trial = [(0, 0), (1, 0), (3, 0), (4, 0), (5, 2)];
        let other_end = [(0, 0), (1, 0), (2, 1), (3, 0), (6, 2)];
        let same_edit = [(0, 0), (1, 0), (3, 0), (6, 2)];
        assert_eq!(
            shortcut_key(&before, &trial),
            shortcut_key(&other_end, &same_edit)
        );
        let different = [(0, 0), (1, 0), (2, 2), (3, 0), (4, 0), (5, 2)];
        assert_ne!(
            shortcut_key(&before, &trial),
            shortcut_key(&before, &different)
        );
        assert_eq!(
            grid_points(&[(1., 1.), (1.000001, 1.), (2., 2.)], 0.0001),
            vec![(10000, 10000), (20000, 20000)]
        );
    }

    #[test]
    fn multi_bend_shortcut_can_keep_both_approaches_and_gate_order() {
        let mut wire = trace(4, 0.);
        wire.6 = vec![
            (0., 0.),
            (2., 0.),
            (2., 3.),
            (3., 4.),
            (4., 4.),
            (5., 3.),
            (6., 4.),
            (7., 4.),
            (8., 3.),
            (8., 7.),
            (12., 7.),
        ];
        let expected = vec![(0., 0.), (2., 0.), (2., 3.), (8., 3.), (8., 7.), (12., 7.)];
        let mut gates = Gates::default();
        gates.push((2.5, 2.5), (2.5, 4.5));
        gates.push((7.5, 2.5), (7.5, 4.5));
        for arc in [false, true] {
            assert!(simplifications(&wire, &wire.6, arc, || Ok(true))
                .unwrap()
                .any(|p| p == expected));
            assert_eq!(
                gates.crossings(&expected, 1e-5),
                gates.crossings(&wire.6, 1e-5)
            );
        }
        assert!(angles(&expected).0 < angles(&wire.6).0);
    }

    #[test]
    fn tangent_fillet_replaces_an_irregular_run_across_many_samples() {
        let mut wire = trace(7, 0.);
        wire.6 = vec![(0., 0.), (3., 0.)];
        for end in [(3.5, 0.6), (4.5, 0.25), (6., 0.5)] {
            let start = *wire.6.last().unwrap();
            for step in 1..=20 {
                wire.6
                    .push(add(start, mul(sub(end, start), step as f64 / 20.)));
            }
        }
        wire.6.push((10., 2.5));
        let mut gates = Gates::default();
        gates.push((1., -0.1), (1., 0.1));
        gates.push((9., 1.95), (9., 2.05));
        let signature = gates.crossings(&wire.6, 1e-5);
        assert_eq!(signature.len(), 2);
        let expected = arc_corner((0., 0.), (5., 0.), (10., 2.5));
        let matches = |path: &[Point]| {
            path.len() == expected.len() && path.iter().zip(&expected).all(|(&a, &b)| close(a, b))
        };
        let trial = simplifications(&wire, &wire.6, true, || Ok(true))
            .unwrap()
            .find(|p| matches(p))
            .unwrap();
        assert_eq!(gates.crossings(&trial, 1e-5), signature);
        assert_eq!(angles(&trial).0, 1);
        assert_eq!(angles(&trial).1, 0);
        assert!(angles(&trial).2 >= angles(&wire.6).2);
        assert!(length(&trial) < length(&wire.6));
        assert!(!simplifications(&wire, &wire.6, false, || Ok(true))
            .unwrap()
            .any(|p| matches(&p)));
        assert!(simplifications(&wire, &wire.6, true, || Ok(false))
            .unwrap()
            .next()
            .is_none());
    }

    #[test]
    fn parallel_shortcuts_slide_together_inside_the_original_gates() {
        let path = [
            (0., 0.),
            (2., 0.),
            (2.5, 2.3),
            (4., 2.3),
            (7., 1.7),
            (8.5, 1.7),
            (9., 4.),
            (17., 4.),
        ];
        let mut gates = Gates::default();
        gates.push((1., -0.1), (1., 0.1));
        gates.push((5.5, 1.9), (5.5, 2.1));
        gates.push((10., 3.9), (10., 4.1));
        let signature = gates.crossings(&path, 1e-5);
        assert_eq!(signature.len(), 3);
        for arc in [false, true] {
            let mut choices = Vec::new();
            parallel_shortcuts(&path, length(&path), arc, &mut choices);
            assert_eq!(choices.len(), 2);
            assert_ne!(gates.crossings(&choices[0], 1e-5), signature);
            let best = &choices[1];
            assert_eq!(gates.crossings(best, 1e-5), signature);
            assert_eq!(angles(best).0, 2);
            assert_eq!(angles(best).1, 0);
            assert!(length(best) < length(&path));
            if !arc {
                assert!(best.windows(2).all(|p| octilinear(sub(p[1], p[0]))));
            }
        }
    }

    #[test]
    fn nearby_elastic_legs_snap_to_a_shared_axis_but_divergent_legs_do_not() {
        let mut path = [
            (0., 0.),
            (0.2, 3.),
            (3., 3.5),
            (1., 6.5),
            (3.9, 7.),
            (4., 10.),
        ];
        let mut choices = Vec::new();
        parallel_shortcuts(&path, length(&path), false, &mut choices);
        assert!(!choices.is_empty());
        for points in &choices {
            assert!(points.windows(2).all(|p| octilinear(sub(p[1], p[0]))));
            assert!(points[1].0.abs() < EPS && (points[2].0 - 4.).abs() < EPS);
            assert!(length(points) < length(&path));
        }
        choices.clear();
        path[1] = (0.7, 3.);
        path[4] = (4.7, 7.);
        parallel_shortcuts(&path, length(&path), false, &mut choices);
        assert!(choices.is_empty());
    }

    #[test]
    fn parallel_shortcuts_skip_longer_or_reversed_approaches() {
        let mut path = [(0., 0.), (1., 0.), (5., 1.), (9., 2.), (10., 2.)];
        let mut choices = Vec::new();
        for arc in [false, true] {
            parallel_shortcuts(&path, length(&path), arc, &mut choices);
        }
        path[3] = (12., 2.);
        parallel_shortcuts(&path, length(&path), false, &mut choices);
        assert!(choices.is_empty());
    }

    #[test]
    fn pad_approach_starts_centered_on_axis() {
        let pad = (
            (0., 0.),
            vec![
                (-0.4, -0.2),
                (0.4, -0.2),
                (0.4, 0.2),
                (-0.4, 0.2),
                (-0.4, -0.2),
            ],
        );
        let diagonal = [(0.1, 0.1), (2., 0.2), (3., 0.)];
        assert!(off_axis(&diagonal, &pad, false));
        assert!(pad_entry(&diagonal, &pad, false, false)
            .iter()
            .any(|p| !off_axis(p, &pad, false)));
    }

    #[test]
    fn vias_remove_unused_sites_and_align_sites_in_a_row() {
        let unused = (99, 99, (3., 3.), 0.3, false);
        assert_eq!(via_edit(unused, &[], &[]), Some(None));
        let a = (0, 0, (0.1, 0.), 0.3, false);
        let neighbours = [(1, 0, (0., -1.), 0.3, false), (2, 0, (0., 1.), 0.3, false)];
        let mut attached = trace(0, 0.);
        attached.8 = Some((0, 50));
        assert_eq!(via_edit(a, &neighbours, &[attached]), Some(Some((0., 0.))));
    }

    #[test]
    fn width_proposals_are_for_eligible_power_only() {
        let mut t = trace(0, 0.);
        assert_eq!(widen(&t), Some(0.25));
        t.5 = false;
        assert_eq!(widen(&t), None);
    }

    #[test]
    fn gate_signature_preserves_order_and_direction() {
        let mut gates = Gates::default();
        gates.push((1., -2.), (1., 2.));
        gates.push((2., -2.), (2., 2.));
        let original = [(0., 0.), (3., 0.)];
        let moved = [(0., 0.), (1.5, 0.3), (3., 0.)];
        assert_eq!(
            gates.crossings(&original, 1e-5),
            gates.crossings(&moved, 1e-5)
        );
        assert_ne!(
            gates.crossings(&original, 1e-5),
            gates.crossings(&[(3., 0.), (0., 0.)], 1e-5)
        );
        assert_ne!(
            gates.crossings(&original, 1e-5),
            gates.crossings(&[(0., 0.), (3., 7.), (3., 0.)], 1e-5)
        );
    }
}

#[pyfunction]
pub fn budget25(stage:usize,seconds:f64,remaining:f64,reserve:f64)->bool {
    // Cumulative deadlines. Unused time rolls over to later passes.
    let fraction=[0.26,0.36,0.41,0.48,0.60,0.70,0.80,0.90][stage.min(7)];
    remaining > reserve.max((1.0-fraction)*seconds)
}
fn stage25(p:Option<&Bound<'_,PyAny>>,mode:u8,stage:usize,name:&str)->PyResult<()> {
    if mode>0 {if let Some(cb)=p {cb.call1(("schedule25",stage,name))?;}}
    Ok(())
}
#[test]
fn reserved_audit_budget(){
    assert!(!budget25(0,100.,70.,8.));
    assert!(budget25(1,100.,70.,8.));
    assert!(!budget25(7,100.,11.,12.));
}
