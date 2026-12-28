//! Repair one clearance to a generated via in a provisional checkpoint.
//! Existing via legality, topology guards and the full multilayer DRC are
//! authoritative. A coincident or shared terminal is never a movable hinge.
use pyo3::prelude::*;
use std::collections::BTreeMap;

type Point = (f64, f64);
type Trace = Vec<Point>;
type Lines = BTreeMap<i64, Trace>;
// (source, destination, net, parent, layer)
type Ends = BTreeMap<i64, (i64, i64, i64, Option<i64>, usize)>;
type Via = (i64, i64, Point, f64);
type Marker = (usize, String, Vec<i64>, f64, f64, Point);
type Trial = (i64, Point, Lines);

fn distance(a: Point, b: Point) -> f64 {
    (a.0 - b.0).hypot(a.1 - b.1)
}

fn propose(pitch: f64, sites: &[Via], ends: &Ends, lines: &Lines, issues: &[Marker]) -> Vec<Trial> {
    let mut out = Vec::new();
    if !pitch.is_finite() || pitch <= 0.0 {
        return out;
    }
    let mut legs = BTreeMap::<i64, Vec<i64>>::new();
    for (&w, &(a, b, ..)) in ends {
        legs.entry(a).or_default().push(w);
        legs.entry(b).or_default().push(w);
    }
    for (layer, rule, wires, actual, needed, at) in issues {
        if rule != "clearance" || wires.len() != 1 || *actual <= 0.0 {
            continue;
        }
        let shift = needed - actual + 0.001;
        if !(0.001..=0.03_f64.min(0.12 * pitch)).contains(&shift) {
            continue;
        }
        let Some(&(_, _, foreign, _, li)) = ends.get(&wires[0]) else {
            continue;
        };
        if li != *layer {
            continue;
        }
        let Some(line) = lines.get(&wires[0]) else {
            continue;
        };
        for &(pad, net, centre, radius) in sites {
            if net < 0 || net == foreign || radius <= 0.0 || !radius.is_finite() {
                continue;
            }
            // The DRC marker is halfway between the centreline and the copper.
            // The DRC tests a circumscribed 16-gon (board.circle_polygon).
            // Its support radius varies between apothem and circumradius.
            // This bounds which via to try, never the accepted clearance.
            let envelope = (radius - 1e-8)..=(radius / (std::f64::consts::PI / 16.).cos() + 1e-8);
            if !envelope.contains(&(distance(centre, *at) - actual * 0.5)) {
                continue;
            }
            let Some(ws) = legs.get(&pad) else {
                continue;
            };
            if ws.len() != 2 || ws[0] == ws[1] {
                continue;
            }
            let a = ends[&ws[0]];
            let b = ends[&ws[1]];
            if a.2 != net || b.2 != net || a.3.is_none() || a.3 != b.3 || a.4 == b.4 {
                continue;
            }
            let Some(foot) = line
                .windows(2)
                .map(|p| crate::shove29::foot(centre, p[0], p[1]))
                .min_by(|a, b| distance(centre, *a).total_cmp(&distance(centre, *b)))
            else {
                continue;
            };
            let d = distance(centre, foot);
            if d <= 1e-9 || !envelope.contains(&(d - actual)) {
                continue;
            }
            let next = (
                centre.0 + (centre.0 - foot.0) * shift / d,
                centre.1 + (centre.1 - foot.1) * shift / d,
            );
            let mut patch = Lines::new();
            for &w in ws {
                let Some(orig) = lines.get(&w) else {
                    break;
                };
                if orig.len() < 2 {
                    break;
                }
                let mut trace = orig.clone();
                let i = if ends[&w].0 == pad {
                    0
                } else {
                    trace.len() - 1
                };
                let j = if i == 0 { 1 } else { i - 1 };
                if distance(trace[i], centre) > 1e-7 || distance(trace[j], centre) < 2. * shift {
                    break;
                }
                trace[i] = next;
                patch.insert(w, trace);
            }
            if patch.len() == 2 && !out.iter().any(|t: &Trial| t.0 == pad) {
                out.push((pad, next, patch));
                if out.len() == 4 {
                    return out;
                }
            }
        }
    }
    out
}

#[pyfunction]
pub fn via_trials34(
    pitch: f64,
    sites: Vec<Via>,
    ends: Ends,
    lines: Lines,
    issues: Vec<Marker>,
) -> Vec<Trial> {
    propose(pitch, &sites, &ends, &lines, &issues)
}

// Require a strict subset of the previous markers. No replacement with
// a smaller violation at a different location, on a new net or layer.
#[pyfunction]
pub fn via_accept34(before: Vec<Marker>, after: Vec<Marker>) -> bool {
    if after.len() >= before.len() {
        return false;
    }
    let mut prior = before;
    for (layer, kind, wires, dist, req, at) in after {
        let Some(i) = prior.iter().position(|(li, k, w, d, r, pt)| {
            *li == layer
                && *k == kind
                && *w == wires
                && (req - dist) <= r - d + 1e-10
                && distance(*pt, at) < 1e-6
        }) else {
            return false;
        };
        prior.swap_remove(i);
    }
    true
}

#[cfg(test)]
mod tests {
    use super::*;
    fn error() -> Marker {
        (0, "clearance".into(), vec![1], 0.24, 0.25, (2., 0.12))
    }
    #[test]
    fn both_legs_move_and_shared_via_is_fixed() {
        let sites = vec![(20, 5, (2., 0.44), 0.2)];
        let mut ends = Ends::from([
            (1, (2, 3, 7, None, 0)),
            (2, (4, 20, 5, Some(10), 0)),
            (3, (20, 5, 5, Some(10), 1)),
        ]);
        let lines = Lines::from([
            (1, vec![(1., 0.), (3., 0.)]),
            (2, vec![(1., 1.), (2., 0.44)]),
            (3, vec![(2., 0.44), (3., 1.)]),
        ]);
        let t = propose(0.4, &sites, &ends, &lines, &[error()]);
        assert_eq!(t.len(), 1);
        assert_eq!(t[0].2[&2][1], t[0].2[&3][0]);
        assert!(t[0].1 .1 > 0.45);
        ends.insert(4, (20, 99, 5, Some(11), 2));
        assert!(propose(0.4, &sites, &ends, &lines, &[error()]).is_empty());
    }
    #[test]
    fn swapping_to_another_layer_is_rejected() {
        let mut other = error();
        other.0 = 1;
        assert!(!via_accept34(vec![error(), error()], vec![other]));
        assert!(via_accept34(vec![error()], vec![]));
    }
}
