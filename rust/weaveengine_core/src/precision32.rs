//! Native copper construction. All distances are in mm. Extra room, when
//! available, is *added* to design clearances, including the operator's margin.
//! No allowance is subtracted in DRC or in the export validation.
use pyo3::prelude::*;
use std::collections::{BTreeMap, BTreeSet};

type Wire = i64;
type Point = (f64, f64);
type Lines = BTreeMap<Wire, Vec<Point>>;
// Net, width over base (half), own terminal on either side, breathing room.
type Entry = (i64, f64, bool, bool, f64, f64);
type Conflict = (String, Vec<Wire>, f64, f64, Point);

/// Reproduce the funnel's exact disc offsets from both ends before allocating
/// the geometric guard. Terminal windows and same-net merging stay unchanged.
fn sweep(row: &[Entry], pitch: f64, via: (f64, i64), reverse: bool, guard: f64) -> Vec<f64> {
    let mut distances = vec![0.; row.len()];
    let mut r = 0.;
    for k in 0..row.len() {
        let i = if reverse { row.len() - 1 - k } else { k };
        let (net, half, own_a, own_b, breath_a, breath_b) = row[i];
        let (own, breath) = if reverse {
            (own_b, breath_b)
        } else {
            (own_a, breath_a)
        };
        if k == 0 {
            if !own {
                // A bare map vertex already accounts for the pad inflation.
                // Protect its six-decimal coordinates without introducing a
                // large arc at every formerly point-like corner. An own-net
                // via remains touchable.
                r = half
                    + if via.0 > 0. && via.1 == net {
                        0.
                    } else {
                        guard.min(0.00001)
                    };
            }
        } else {
            let other = row[if reverse { i + 1 } else { i - 1 }];
            if net < 0 || net != other.0 {
                r += pitch + other.1 + half + guard;
            }
        }
        if via.0 > 0. && net != via.1 && !own {
            r = r.max(via.0 + half + guard);
        }
        distances[i] = r + (k + 1) as f64 * breath;
    }
    distances
}

/// Both tangent arcs may extend outwards. Bound their joint error by twice
/// the tessellator's sagitta plus one fifth micron for coordinate rounding.
/// On tight gates spend at most half the smallest remaining space. The sum of
/// opposite offsets grows by at most (row.len()+1)*guard for every wire.
#[pyfunction]
pub fn precision32(
    length: f64,
    pitch: f64,
    row: Vec<Entry>,
    left: (f64, i64),
    right: (f64, i64),
    arc_out: f64,
) -> (Vec<f64>, Vec<f64>) {
    let offsets = |g| {
        (
            sweep(&row, pitch, left, false, g),
            sweep(&row, pitch, right, true, g),
        )
    };
    let base = offsets(0.);
    let room = base
        .0
        .iter()
        .zip(&base.1)
        .fold(length, |r, (a, b)| r.min(length - a - b));
    let guard = (2.0 * arc_out + 0.0002).min(0.5 * room / (row.len() + 1) as f64);
    if guard > 1e-9 && guard.is_finite() {
        offsets(guard)
    } else {
        base
    }
}

fn delta(a: Point, b: Point) -> Point {
    (a.0 - b.0, a.1 - b.1)
}
fn dot(a: Point, b: Point) -> f64 {
    a.0 * b.0 + a.1 * b.1
}
fn add(a: Point, b: Point, t: f64) -> Point {
    (a.0 + t * b.0, a.1 + t * b.1)
}
fn norm(a: Point) -> f64 {
    dot(a, a).sqrt()
}

/// The DRC reports the midpoint of a shortest segment. Projecting its
/// midpoint onto either centreline gives two opposite outward normals.
fn contact(line: &[Point], at: Point) -> Option<(usize, f64, Point)> {
    if line.len() < 3 {
        return None;
    }
    let mut best = None;
    let mut distance = f64::INFINITY;
    for (i, p) in line.windows(2).enumerate() {
        let d = delta(p[1], p[0]);
        let n2 = dot(d, d);
        if n2 < 1e-20 {
            continue;
        }
        let t = (dot(delta(at, p[0]), d) / n2).clamp(0., 1.);
        let v = delta(add(p[0], d, t), at);
        let r = norm(v);
        if r < distance {
            distance = r;
            best = if r > 1e-9 {
                Some((i, t, (v.0 / r, v.1 / r)))
            } else {
                None
            };
        }
    }
    best.filter(|&(i, t, _)| (i > 0 || t > 0.2) && (i + 2 < line.len() || t < 0.8))
}

const LIMIT: f64 = 0.001;
/// One bounded pass on local supports. Keep every endpoint fixed, avoid
/// moving a long trace wholesale and avoid a pointy bump on a sampled arc.
#[pyfunction]
pub fn nudge32(lines: Lines, conflicts: Vec<Conflict>) -> Lines {
    let mut moves = Lines::new();
    for (kind, wires, distance, required, at) in conflicts {
        let deficit = required - distance;
        if !matches!(kind.as_str(), "clearance" | "spacing") || !(deficit > 0. && deficit <= LIMIT)
        {
            continue;
        }
        let hits: Vec<_> = wires
            .iter()
            .filter_map(|&wire| Some((wire, contact(lines.get(&wire)?, at)?)))
            .collect();
        for &(wire, (i, t, normal)) in &hits {
            let line = &lines[&wire];
            let displ = moves
                .entry(wire)
                .or_insert_with(|| vec![(0., 0.); line.len()]);
            let base = add(displ[i], delta(displ[i + 1], displ[i]), t);
            let missing = (deficit + 0.00001) / (hits.len() as f64) - dot(base, normal);
            if missing <= 0. {
                continue;
            }
            let weight = if i == 0 {
                t
            } else if i + 2 == line.len() {
                1. - t
            } else {
                1.
            };
            for (mut j, forward) in [(i, false), (i + 1, true)] {
                let mut run = 0.;
                while j > 0 && j + 1 < line.len() && run < 0.25 {
                    let target = add(displ[j], normal, (missing / weight) * (1. - run / 0.25));
                    let scale = (0.0015 / norm(target).max(1e-12)).min(1.);
                    displ[j] = (target.0 * scale, target.1 * scale);
                    let next = if forward { j + 1 } else { j - 1 };
                    run += norm(delta(line[next], line[j]));
                    j = next;
                }
            }
        }
    }
    moves
        .into_iter()
        .filter_map(|(wire, d)| {
            let line = &lines[&wire];
            let proposal: Vec<Point> = line.iter().zip(d).map(|(&x, u)| add(x, u, 1.)).collect();
            if proposal
                .windows(2)
                .zip(line.windows(2))
                .any(|(p, q)| dot(delta(p[1], p[0]), delta(q[1], q[0])) <= 0.)
            {
                None
            } else {
                Some((wire, proposal))
            }
        })
        .collect()
}

/// The adapter checks the whole layer. Never trade one issue for another,
/// worsen an existing shortfall or apply a correction without an improvement.
/// Return all implicated wires for one optional retry without those moves.
#[pyfunction]
pub fn accept_nudge32(before: Vec<Conflict>, after: Vec<Conflict>) -> (bool, Vec<Wire>) {
    let old_count = before.len();
    let mut deficits: BTreeMap<_, Vec<(f64, Point)>> = BTreeMap::new();
    for (kind, mut wires, d, r, at) in before {
        wires.sort_unstable();
        deficits.entry((kind, wires)).or_default().push((r - d, at));
    }
    for v in deficits.values_mut() {
        v.sort_by(|a, b| a.0.total_cmp(&b.0));
    }
    let mut blocked = BTreeSet::new();
    for (kind, wires, d, r, at) in &after {
        let mut ids = wires.clone();
        ids.sort_unstable();
        if let Some(record) = deficits.get_mut(&(kind.clone(), ids)) {
            if let Some(j) = record
                .iter()
                .position(|(v, site)| r - d <= *v + 1e-9 && norm(delta(*at, *site)) <= 0.005)
            {
                record.remove(j);
                continue;
            }
        }
        blocked.extend(wires.iter().copied());
    }
    (
        after.len() < old_count && blocked.is_empty(),
        blocked.into_iter().collect(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    const A: Entry = (5, 0., false, false, 0., 0.);
    const B: Entry = (6, 0., false, false, 0., 0.);
    const FREE: (f64, i64) = (0., -1);

    #[test]
    fn spacing_compensates_two_arcs_only_if_room() {
        let (l, r) = precision32(2., 0.41, vec![A, B], FREE, FREE, 0.0004);
        assert!(l[1] - l[0] > 0.4108 && r[0] - r[1] > 0.4108);
        let (l, r) = precision32(0.41, 0.41, vec![A, B], FREE, FREE, 0.0004);
        assert_eq!(l, vec![0., 0.41]);
        assert_eq!(r, vec![0.41, 0.]);
        let (l, r) = precision32(0.4102, 0.41, vec![A, B], FREE, FREE, 0.0004);
        assert!((0..2).all(|i| l[i] + r[i] <= 0.4101 && l[i] + r[i] > 0.41));
    }

    #[test]
    fn own_pad_and_same_net_do_not_pay_an_extra_pitch() {
        let (l, r) = precision32(
            2.,
            0.41,
            vec![(5, 0., true, false, 0., 0.), A],
            FREE,
            (0.63, 5),
            0.0004,
        );
        assert_eq!(l, vec![0., 0.]);
        assert_eq!(r, vec![0., 0.]);
        let (l, _) = precision32(2., 0.41, vec![A], (0.63, 7), FREE, 0.0004);
        assert!(l[0] > 0.63);
    }

    fn violation(wire: i64, need: f64) -> Conflict {
        ("clearance".to_string(), vec![wire], 0.3, need, (1., 1.))
    }

    #[test]
    fn projection_keeps_terminals_and_does_not_patch_large_deficits() {
        let lines = Lines::from([(3, vec![(0., 0.), (1., 0.), (2., 0.)])]);
        let patch = nudge32(lines.clone(), vec![violation(3, 0.3004)]);
        assert_eq!(patch[&3][0], lines[&3][0]);
        assert_eq!(patch[&3][2], lines[&3][2]);
        assert!(patch[&3][1].1 < -0.0004);
        assert!(nudge32(lines, vec![violation(3, 0.302)]).is_empty());
    }

    #[test]
    fn fewer_issues_does_not_excuse_a_new_or_worse_conflict() {
        let old = vec![violation(1, 0.3005), violation(2, 0.3002)];
        assert!(accept_nudge32(old.clone(), vec![old[1].clone()]).0);
        for bad in [
            violation(3, 0.3001),
            violation(1, 0.3007),
            ("clearance".into(), vec![1], 0.3, 0.3001, (1., -1.)),
        ] {
            assert!(!accept_nudge32(old.clone(), vec![bad]).0);
        }
    }
}
