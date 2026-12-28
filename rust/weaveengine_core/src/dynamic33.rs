//! Replace a pending edge of the seed tree by a bridge across the same cut.
//! The two sides only grow along already placed connections. Rebuilding them
//! for the current net avoids retaining unions invalidated by a rip or undo.
use pyo3::prelude::*;
use std::collections::{BTreeMap, BTreeSet};

type Pad = (usize, (f64, f64), Vec<usize>);
type Trial = (f64, f64, usize, bool); // path cost, length, new vias, over capacity
type Bridge = (usize, usize, f64, Vec<usize>);

fn group(seed: usize, graph: &BTreeMap<usize, Vec<usize>>) -> BTreeSet<usize> {
    let mut seen = BTreeSet::new();
    let mut stack = vec![seed];
    while let Some(id) = stack.pop() {
        if seen.insert(id) {
            if let Some(next) = graph.get(&id) {
                stack.extend(next.iter().copied());
            }
        }
    }
    seen
}

fn distance(a: &Pad, b: &Pad) -> f64 {
    let (_, (x, y), _) = a;
    let (_, (u, v), _) = b;
    (x - u).hypot(y - v)
}

#[pyfunction]
#[pyo3(signature = (src, dst, pads, placed, baseline))]
pub fn pad_targets33(
    src: usize,
    dst: usize,
    pads: Vec<Pad>,
    placed: Vec<(usize, usize)>,
    baseline: Option<Trial>,
) -> Vec<Bridge> {
    if placed.is_empty() || src == dst {
        return vec![];
    }
    let pads: BTreeMap<_, _> = pads.iter().map(|p| (p.0, p)).collect();
    let (Some(&a), Some(&b)) = (pads.get(&src), pads.get(&dst)) else {
        return vec![];
    };
    if let Some((_, length, 0, false)) = baseline {
        if length <= 1.35 * distance(a, b) {
            return vec![]; // keep a clean direct route, with no extra search
        }
    }
    let mut graph = BTreeMap::<usize, Vec<usize>>::new();
    for (u, v) in placed {
        graph.entry(u).or_default().push(v);
        graph.entry(v).or_default().push(u);
    }
    let left = group(src, &graph);
    if left.contains(&dst) {
        return vec![];
    }
    let right = group(dst, &graph);
    // Bound the product even for a high fanout rail. Keep the two original
    // terminals so that a single endpoint can be changed independently.
    let side = |ids: BTreeSet<usize>, start: &Pad, goal: &Pad| {
        let mut items: Vec<_> = ids.into_iter().filter_map(|i| pads.get(&i).copied()).collect();
        items.sort_by(|x, y| {
            (x.0 != start.0)
                .cmp(&(y.0 != start.0))
                .then_with(|| distance(x, goal).total_cmp(&distance(y, goal)))
                .then_with(|| x.0.cmp(&y.0))
        });
        items.truncate(16);
        items
    };
    let first = side(left, a, b);
    let last = side(right, b, a);
    let mut options = Vec::new();
    for p in first {
        for q in &last {
            if (p.0, q.0) == (src, dst) {
                continue;
            }
            let chord = distance(p, q);
            if !chord.is_finite() || chord <= 0. {
                continue;
            }
            if let Some((_, length, _, false)) = baseline {
                if chord >= length * 0.9 {
                    continue;
                }
            }
            let layers: Vec<_> = p.2.iter().copied().filter(|l| q.2.contains(l)).collect();
            if !layers.is_empty() {
                options.push((p.0, q.0, chord, layers));
            }
        }
    }
    options.sort_by(|a, b| a.2.total_cmp(&b.2).then((a.0, a.1).cmp(&(b.0, b.1))));
    options.truncate(if baseline.is_some() { 2 } else { 3 });
    options
}

/// Compare actual path prices, not straight-line guesses. In particular a
/// straight-line shortcut that needs to backtrack cannot displace a sound path.
#[pyfunction]
#[pyo3(signature = (baseline, trials))]
pub fn pad_choice33(baseline: Option<Trial>, trials: Vec<Trial>) -> Option<usize> {
    trials.iter().enumerate()
        .filter(|(_, t)| t.0.is_finite() && t.1.is_finite() && t.2 == 0 && !t.3)
        .filter(|(_, t)| match baseline {
            Some((price, length, _, false)) => t.0 + 1e-9 < price && t.1 < length,
            _ => true,
        })
        .min_by(|(_, a), (_, b)| a.0.total_cmp(&b.0).then_with(|| a.1.total_cmp(&b.1)))
        .map(|(i, _)| i)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn bridge_tracks_cuts_and_masks() {
        let pads = vec![
            (1, (0., 0.), vec![0, 1]),
            (2, (8., 0.), vec![0]),
            (3, (10., 0.), vec![0]),
            (4, (12., 0.), vec![1]),
            (5, (9., 0.), vec![0]),
        ];
        let targets = |edges| pad_targets33(1, 4, pads.clone(), edges, None);
        assert_eq!(targets(vec![(1, 2), (3, 4)]), vec![(2, 3, 2., vec![0]), (1, 3, 10., vec![0])]);
        assert_eq!(targets(vec![(3, 4)]), vec![(1, 3, 10., vec![0])]);
        assert!(targets(vec![(1, 2)]).is_empty());
        assert!(targets(vec![(1, 2), (2, 3), (3, 4)]).is_empty());
        assert!(pad_targets33(1, 4, pads, vec![(3, 4)], Some((12., 12., 0, false))).is_empty());
    }

    #[test]
    fn only_prefer_paid_improvements_or_rescue() {
        let paths = vec![(3., 4., 0, true), (5., 4., 0, false), (4., 3., 0, false)];
        assert_eq!(pad_choice33(None, paths.clone()), Some(2));
        assert_eq!(pad_choice33(Some((3., 3., 0, false)), paths.clone()), None);
        assert_eq!(pad_choice33(Some((3., 3., 0, true)), paths), Some(2));
    }
}
